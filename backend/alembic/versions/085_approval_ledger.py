"""审批决定账本规范化 + 调度租约表 + 评测列表索引（批次七十七）。

单 head 084→085，可重复 upgrade（先 introspect 再建对象；回填只补缺失键）。

新增：

- ``agent_task_approval_decisions``：审批收件箱的**可重建读模型**。真源仍是
  ``agent_tasks.context_snapshot.run.approval_decisions``；本表把账本展开为
  索引行（``(task_id, args_hash)`` 唯一），列表 COUNT/排序不再对每个请求做
  两次 JSON 展开。升级时从既有 JSON 快照回填；随后写路径在审批 CAS 成功的
  同一事务内同步投影。
- ``workflow_scheduler_leases``：单行调度器 leader 租约（多副本只让一个副本
  扫描/领取；原子领取仍是执行去重防线）。
- 评测列表索引：``eval_online_samples(org,captured_at,id)`` 与
  ``eval_dataset_cases(dataset_id,id)``，服务 keyset 分页/无 filesort 排序。

downgrade 只回收本迁移新增的表与索引，不触碰既有行。
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import sqlalchemy as sa

from alembic import op

revision = "085_approval_ledger"
down_revision = "084_multi_agent_orchestration"
branch_labels = None
depends_on = None

DECISIONS = "agent_task_approval_decisions"
LEASES = "workflow_scheduler_leases"
AGENT_TASKS = "agent_tasks"

DECISION_INDEXES: tuple[tuple[str, list[str]], ...] = (
    (
        "ix_agent_task_approval_decisions_org_sort",
        ["organization_id", "sort_epoch", "task_id", "args_hash"],
    ),
    (
        "ix_agent_task_approval_decisions_org_user_sort",
        ["organization_id", "user_id", "sort_epoch", "task_id", "args_hash"],
    ),
    (
        "ix_agent_task_approval_decisions_org_decision_sort",
        ["organization_id", "decision", "sort_epoch", "task_id", "args_hash"],
    ),
    ("ix_agent_task_approval_decisions_task", ["task_id"]),
)
AGENT_TASK_APPROVAL_COLUMNS: tuple[tuple[str, sa.types.TypeEngine, str], ...] = (
    (
        "approval_sort_epoch",
        sa.BigInteger(),
        "pending 排序键（requested_at epoch；缺失回退任务创建时间）",
    ),
    ("approval_expires_epoch", sa.BigInteger(), "pending 过期时间 epoch 秒（NULL=无限等待）"),
    ("approval_args_hash", sa.String(64), "pending 动作参数指纹（收件箱去重键）"),
)
AGENT_TASK_APPROVAL_INDEXES: tuple[tuple[str, list[str]], ...] = (
    ("ix_agent_tasks_org_approval_sort", ["organization_id", "approval_sort_epoch", "id"]),
    (
        "ix_agent_tasks_org_status_approval_sort",
        ["organization_id", "status", "approval_sort_epoch", "approval_expires_epoch"],
    ),
)

EVAL_INDEXES: tuple[tuple[str, str, list[str]], ...] = (
    (
        "ix_eval_online_samples_org_captured_id",
        "eval_online_samples",
        ["organization_id", "captured_at", "id"],
    ),
    (
        "ix_eval_dataset_cases_dataset_id_id",
        "eval_dataset_cases",
        ["dataset_id", "id"],
    ),
)


def _tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def _index_names(table: str) -> set[str]:
    try:
        return {index["name"] for index in sa.inspect(op.get_bind()).get_indexes(table)}
    except Exception:  # pragma: no cover - 方言不支持 introspection
        return set()


def _ensure_indexes(table: str, specs: tuple[tuple[str, list[str]], ...]) -> None:
    existing = _index_names(table)
    for name, columns in specs:
        if name not in existing:
            op.create_index(name, table, columns)


def _create_decisions_table(tables: set[str]) -> None:
    if DECISIONS in tables:
        return
    op.create_table(
        DECISIONS,
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True, nullable=False),
        sa.Column(
            "organization_id",
            sa.Integer(),
            sa.ForeignKey("organizations.id"),
            nullable=False,
            comment="所属组织（冗余自任务，收件箱作用域过滤）",
        ),
        sa.Column(
            "user_id",
            sa.Integer(),
            sa.ForeignKey("users.id"),
            nullable=False,
            comment="请求人（冗余自任务）",
        ),
        sa.Column("session_id", sa.String(36), nullable=True, comment="会话 id（冗余）"),
        sa.Column(
            "task_id",
            sa.String(36),
            sa.ForeignKey("agent_tasks.id"),
            nullable=False,
            comment="任务 id（真源快照所在行）",
        ),
        sa.Column("args_hash", sa.String(64), nullable=False, comment="动作参数指纹"),
        sa.Column("tool_name", sa.String(128), nullable=False, comment="工具名"),
        sa.Column(
            "decision",
            sa.String(16),
            nullable=False,
            comment="approve/deny（映射 approved/rejected）",
        ),
        sa.Column(
            "requested_at_epoch", sa.BigInteger(), nullable=True, comment="请求时间 epoch 秒"
        ),
        sa.Column(
            "sort_epoch",
            sa.BigInteger(),
            nullable=False,
            comment="排序键：请求时间 → 决定时间 → 任务创建时间（epoch 秒）",
        ),
        sa.Column("decided_at", sa.DateTime(), nullable=True, comment="决定时间（naive UTC）"),
        sa.Column("decided_by", sa.Integer(), nullable=True, comment="决定人 user id"),
        sa.Column("risk_level", sa.String(16), nullable=True),
        sa.Column("reason_code", sa.String(64), nullable=True),
        sa.Column("args_summary", sa.JSON(), nullable=True, comment="脱敏后的参数摘要"),
        sa.Column(
            "args_redacted",
            sa.Boolean(),
            nullable=False,
            comment="摘要是否已脱敏",
        ),
        sa.Column(
            "expires_at_epoch", sa.BigInteger(), nullable=True, comment="审批过期时间 epoch 秒"
        ),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint(
            "task_id", "args_hash", name="uq_agent_task_approval_decisions_task_hash"
        ),
        comment="审批决定账本的规范化读模型（可从 JSON 快照重建）",
    )


def _create_leases_table(tables: set[str]) -> None:
    if LEASES in tables:
        return
    op.create_table(
        LEASES,
        sa.Column("name", sa.String(64), primary_key=True, nullable=False),
        sa.Column("owner", sa.String(128), nullable=True, comment="持有者实例 id"),
        sa.Column("expires_at", sa.DateTime(), nullable=True, comment="租约到期（naive UTC）"),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        comment="调度器 leader 租约（单行/租约名）",
    )


def _parse_fragment(raw: Any) -> Any:
    if raw is None or isinstance(raw, (dict, list)):
        return raw
    if isinstance(raw, (str, bytes, bytearray)):
        try:
            return json.loads(raw)
        except (TypeError, ValueError):
            return None
    return None


def _epoch_value(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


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
    if parsed.tzinfo is None:
        return parsed
    return parsed.astimezone(UTC).replace(tzinfo=None)


def _as_datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value.replace(tzinfo=None) if value.tzinfo else value
    if isinstance(value, str):
        return _iso_to_naive_utc(value)
    return None


def _backfill_decisions() -> int:
    """把既有 ``run.approval_decisions`` 展开进读模型；只补缺失键。"""
    bind = op.get_bind()
    agent_tasks = sa.table(
        AGENT_TASKS,
        sa.column("id", sa.String),
        sa.column("user_id", sa.Integer),
        sa.column("organization_id", sa.Integer),
        sa.column("session_id", sa.String),
        sa.column("created_at", sa.DateTime),
        sa.column("context_snapshot", sa.JSON),
    )
    decisions = sa.table(
        DECISIONS,
        sa.column("organization_id", sa.Integer),
        sa.column("user_id", sa.Integer),
        sa.column("session_id", sa.String),
        sa.column("task_id", sa.String),
        sa.column("args_hash", sa.String),
        sa.column("tool_name", sa.String),
        sa.column("decision", sa.String),
        sa.column("requested_at_epoch", sa.BigInteger),
        sa.column("sort_epoch", sa.BigInteger),
        sa.column("decided_at", sa.DateTime),
        sa.column("decided_by", sa.Integer),
        sa.column("risk_level", sa.String),
        sa.column("reason_code", sa.String),
        sa.column("args_summary", sa.JSON),
        sa.column("args_redacted", sa.Boolean),
        sa.column("expires_at_epoch", sa.BigInteger),
        sa.column("created_at", sa.DateTime),
        sa.column("updated_at", sa.DateTime),
    )
    batch_size = 500
    last_id: str | None = None
    inserted = 0
    while True:
        stmt = (
            sa.select(
                agent_tasks.c.id,
                agent_tasks.c.user_id,
                agent_tasks.c.organization_id,
                agent_tasks.c.session_id,
                agent_tasks.c.created_at,
                agent_tasks.c.context_snapshot,
            )
            .order_by(agent_tasks.c.id)
            .limit(batch_size)
        )
        if last_id is not None:
            stmt = stmt.where(agent_tasks.c.id > last_id)
        rows = bind.execute(stmt).all()
        if not rows:
            break
        last_id = str(rows[-1][0])
        batch_ids = [str(row[0]) for row in rows]
        existing = {
            (str(task_id), str(args_hash))
            for task_id, args_hash in bind.execute(
                sa.select(decisions.c.task_id, decisions.c.args_hash).where(
                    decisions.c.task_id.in_(batch_ids)
                )
            ).all()
        }
        pending: dict[tuple[str, str], dict[str, Any]] = {}
        for task_id, user_id, organization_id, session_id, created_at, snapshot in rows:
            if organization_id is None or user_id is None:
                continue
            envelope = _parse_fragment(snapshot)
            if not isinstance(envelope, dict):
                continue
            run_state = envelope.get("run")
            if not isinstance(run_state, dict):
                continue
            records = run_state.get("approval_decisions")
            if not isinstance(records, list):
                continue
            task_created = _as_datetime(created_at)
            task_id_str = str(task_id)
            for record in records:
                if not isinstance(record, dict):
                    continue
                tool_name = record.get("tool_name")
                args_hash = record.get("args_hash")
                decision = record.get("decision")
                if not tool_name or not args_hash or decision not in ("approve", "deny"):
                    continue
                args_hash = str(args_hash)[:64]
                key = (task_id_str, args_hash)
                if key in existing:
                    continue
                requested_epoch = _epoch_value(record.get("requested_at"))
                requested_epoch = int(requested_epoch) if requested_epoch is not None else None
                decided_at = _iso_to_naive_utc(record.get("decided_at"))
                if requested_epoch is not None:
                    sort_epoch = requested_epoch
                elif decided_at is not None:
                    sort_epoch = int(decided_at.replace(tzinfo=UTC).timestamp())
                elif task_created is not None:
                    sort_epoch = int(task_created.replace(tzinfo=UTC).timestamp())
                else:
                    sort_epoch = 0
                summary = record.get("args_summary")
                if not isinstance(summary, list):
                    summary = []
                summary = [str(item)[:200] for item in summary[:12]]
                decided_by = record.get("decided_by")
                if isinstance(decided_by, bool) or not isinstance(decided_by, int):
                    decided_by = None
                now = datetime.now(UTC).replace(tzinfo=None)
                value = {
                    "organization_id": int(organization_id),
                    "user_id": int(user_id),
                    "session_id": session_id,
                    "task_id": task_id_str,
                    "args_hash": args_hash,
                    "tool_name": str(tool_name)[:128],
                    "decision": decision,
                    "requested_at_epoch": requested_epoch,
                    "sort_epoch": sort_epoch,
                    "decided_at": decided_at,
                    "decided_by": decided_by,
                    "risk_level": (
                        str(record["risk_level"])[:16]
                        if record.get("risk_level") is not None
                        else None
                    ),
                    "reason_code": (
                        str(record["reason_code"])[:64]
                        if record.get("reason_code") is not None
                        else None
                    ),
                    "args_summary": summary,
                    "args_redacted": bool(record.get("args_redacted", True)),
                    "expires_at_epoch": (
                        int(expires)
                        if (expires := _epoch_value(record.get("expires_at"))) is not None
                        else None
                    ),
                    "created_at": now,
                    "updated_at": now,
                }
                # 同一 (task, args_hash) 重复记账：保留 decided_at 最新一条，
                # 与收件箱 JSON 路径的「重复只留最新」语义一致。
                previous = pending.get(key)
                if previous is None or (decided_at or now) >= (previous.get("decided_at") or now):
                    pending[key] = value
        values = list(pending.values())
        for index in range(0, len(values), batch_size):
            bind.execute(decisions.insert(), values[index : index + batch_size])
        inserted += len(values)
    return inserted


def _columns(table: str) -> set[str]:
    try:
        return {column["name"] for column in sa.inspect(op.get_bind()).get_columns(table)}
    except Exception:  # pragma: no cover - 方言不支持 introspection
        return set()


def _ensure_agent_task_approval_columns() -> None:
    """agent_tasks 的 pending 排序/过期/去重键（幂等 add + index）。"""
    existing = _columns(AGENT_TASKS)
    for name, column_type, comment in AGENT_TASK_APPROVAL_COLUMNS:
        if name not in existing:
            op.add_column(
                AGENT_TASKS,
                sa.Column(name, column_type, nullable=True, comment=comment),
            )
    _ensure_indexes(AGENT_TASKS, AGENT_TASK_APPROVAL_INDEXES)


def _backfill_approval_columns() -> int:
    """从快照回填 pending 键；无 pending / 缺 args_hash 的行保持 NULL。

    写路径（checkpoint）在后续 checkpoint 中持续维护这三列；这里覆盖迁移
    前的存量行。重复 upgrade 会重新同步（修正半应用/带外写入）。
    """
    bind = op.get_bind()
    agent_tasks = sa.table(
        AGENT_TASKS,
        sa.column("id", sa.String),
        sa.column("created_at", sa.DateTime),
        sa.column("context_snapshot", sa.JSON),
        sa.column("approval_sort_epoch", sa.BigInteger),
        sa.column("approval_expires_epoch", sa.BigInteger),
        sa.column("approval_args_hash", sa.String),
    )
    decisions = sa.table(
        DECISIONS,
        sa.column("task_id", sa.String),
        sa.column("args_hash", sa.String),
    )
    batch_size = 500
    last_id: str | None = None
    updated = 0
    while True:
        stmt = (
            sa.select(
                agent_tasks.c.id,
                agent_tasks.c.created_at,
                agent_tasks.c.context_snapshot,
            )
            .order_by(agent_tasks.c.id)
            .limit(batch_size)
        )
        if last_id is not None:
            stmt = stmt.where(agent_tasks.c.id > last_id)
        rows = bind.execute(stmt).all()
        if not rows:
            break
        last_id = str(rows[-1][0])
        batch_ids = [str(row[0]) for row in rows]
        decided = {
            (str(task_id), str(args_hash))
            for task_id, args_hash in bind.execute(
                sa.select(decisions.c.task_id, decisions.c.args_hash).where(
                    decisions.c.task_id.in_(batch_ids)
                )
            ).all()
        }
        for task_id, created_at, snapshot in rows:
            envelope = _parse_fragment(snapshot)
            run_state = envelope.get("run") if isinstance(envelope, dict) else None
            pending = run_state.get("pending_approval") if isinstance(run_state, dict) else None
            args_hash = (
                str(pending.get("args_hash") or "").strip() if isinstance(pending, dict) else ""
            )
            if not args_hash or (str(task_id), args_hash[:64]) in decided:
                # 无 pending 或同一动作已有决定：列保持 NULL（列路径不再做
                # 每行 NOT EXISTS 去重，必须在这里保证「已决不重复列 pending」）。
                values = {
                    "approval_sort_epoch": None,
                    "approval_expires_epoch": None,
                    "approval_args_hash": None,
                }
            else:
                requested = _epoch_value(pending.get("requested_at"))
                task_created = _as_datetime(created_at)
                if requested is not None:
                    sort_epoch = int(requested)
                elif task_created is not None:
                    sort_epoch = int(task_created.replace(tzinfo=UTC).timestamp())
                else:
                    sort_epoch = 0
                expires_value = _epoch_value(pending.get("expires_at"))
                values = {
                    "approval_sort_epoch": sort_epoch,
                    "approval_expires_epoch": (
                        int(expires_value) if expires_value is not None else None
                    ),
                    "approval_args_hash": args_hash[:64],
                }
            bind.execute(sa.update(agent_tasks).where(agent_tasks.c.id == task_id).values(**values))
            updated += 1
    return updated


def upgrade() -> None:
    tables = _tables()
    _create_decisions_table(tables)
    _create_leases_table(tables)
    _ensure_indexes(DECISIONS, DECISION_INDEXES)
    for name, table, columns in EVAL_INDEXES:
        if table in tables and name not in _index_names(table):
            op.create_index(name, table, columns)
    # 先回填决策账本，pending 列回填才能按 (task_id,args_hash) 去重
    # （列路径不再执行每行 NOT EXISTS）。
    _backfill_decisions()
    _ensure_agent_task_approval_columns()
    _backfill_approval_columns()


def downgrade() -> None:
    tables = _tables()
    for _name, table, _index_cols in EVAL_INDEXES:
        if table in tables and _name in _index_names(table):
            op.drop_index(_name, table_name=table)
    if AGENT_TASKS in tables:
        for name, _index_cols in AGENT_TASK_APPROVAL_INDEXES:
            if name in _index_names(AGENT_TASKS):
                op.drop_index(name, table_name=AGENT_TASKS)
        existing_columns = _columns(AGENT_TASKS)
        for name, _type, _comment in reversed(AGENT_TASK_APPROVAL_COLUMNS):
            if name in existing_columns:
                op.drop_column(AGENT_TASKS, name)
    if LEASES in tables:
        op.drop_table(LEASES)
    if DECISIONS in tables:
        op.drop_table(DECISIONS)

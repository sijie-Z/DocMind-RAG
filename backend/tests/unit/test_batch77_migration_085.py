"""迁移 085（审批决定账本规范化 + 调度租约 + 评测索引）。

覆盖：单头且紧接 084；规范表/租约表结构、索引、唯一约束；JSON 账本回填
（含重复动作保留最新、畸形记录跳过、无组织任务跳过）；重复 upgrade 幂等；
downgrade 只回收本迁移对象、保留存量行；ORM create_all 与 alembic 同形。
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from pathlib import Path

import sqlalchemy as sa
from alembic.config import Config
from alembic.script import ScriptDirectory

from alembic import command

BACKEND_ROOT = Path(__file__).resolve().parents[2]
PREV_REV = "084_multi_agent_orchestration"
NEW_REV = "085_approval_ledger"
DECISIONS = "agent_task_approval_decisions"
LEASES = "workflow_scheduler_leases"

DECISION_COLUMNS: dict[str, tuple[str, int]] = {
    "id": ("INTEGER", 1),
    "organization_id": ("INTEGER", 1),
    "user_id": ("INTEGER", 1),
    "session_id": ("VARCHAR(36)", 0),
    "task_id": ("VARCHAR(36)", 1),
    "args_hash": ("VARCHAR(64)", 1),
    "tool_name": ("VARCHAR(128)", 1),
    "decision": ("VARCHAR(16)", 1),
    "requested_at_epoch": ("BIGINT", 0),
    "sort_epoch": ("BIGINT", 1),
    "decided_at": ("DATETIME", 0),
    "decided_by": ("INTEGER", 0),
    "risk_level": ("VARCHAR(16)", 0),
    "reason_code": ("VARCHAR(64)", 0),
    "args_summary": ("JSON", 0),
    "args_redacted": ("BOOLEAN", 1),
    "expires_at_epoch": ("BIGINT", 0),
    "created_at": ("DATETIME", 1),
    "updated_at": ("DATETIME", 1),
}
LEASE_COLUMNS: dict[str, tuple[str, int]] = {
    "name": ("VARCHAR(64)", 1),
    "owner": ("VARCHAR(128)", 0),
    "expires_at": ("DATETIME", 0),
    "updated_at": ("DATETIME", 1),
}
DECISION_INDEXES = {
    "ix_agent_task_approval_decisions_org_sort",
    "ix_agent_task_approval_decisions_org_user_sort",
    "ix_agent_task_approval_decisions_org_decision_sort",
    "ix_agent_task_approval_decisions_task",
}
EVAL_INDEXES = {
    ("eval_online_samples", "ix_eval_online_samples_org_captured_id"),
    ("eval_dataset_cases", "ix_eval_dataset_cases_dataset_id_id"),
}


AGENT_TASK_APPROVAL_COLUMNS = {
    "approval_sort_epoch",
    "approval_expires_epoch",
    "approval_args_hash",
}
AGENT_TASK_APPROVAL_INDEXES = {
    "ix_agent_tasks_org_approval_sort",
    "ix_agent_tasks_org_status_approval_sort",
}


def _cfg() -> Config:
    cfg = Config(str(BACKEND_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND_ROOT / "alembic"))
    return cfg


def _table_names(db_path: Path) -> set[str]:
    with sqlite3.connect(str(db_path)) as conn:
        return {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def _columns(db_path: Path, table: str) -> dict[str, tuple[str, int]]:
    with sqlite3.connect(str(db_path)) as conn:
        rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    return {row[1]: (str(row[2]).upper(), int(row[3])) for row in rows}


def _index_names(db_path: Path, table: str) -> set[str]:
    with sqlite3.connect(str(db_path)) as conn:
        return {row[1] for row in conn.execute(f"PRAGMA index_list({table})").fetchall()}


def _insert_task(conn, task_id: str, *, org, snapshot) -> None:
    conn.execute(
        "INSERT INTO agent_tasks "
        "(id, user_id, organization_id, session_id, status, query, context_snapshot, "
        "completed_steps, progress, retry_count, created_at) "
        "VALUES (?, 7, ?, 'sess-77', 'COMPLETED', 'q', ?, 0, 0.0, 0, '2026-01-01 00:00:00')",
        (task_id, org, json.dumps(snapshot, ensure_ascii=False)),
    )


def _seed_legacy(db_path: Path) -> None:
    """在 084 schema 上写原始行（ORM 模型已含 085 新列，不能用于旧 schema）。"""
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            "INSERT INTO users "
            "(id, username, email, hashed_password, role, is_active, is_superuser, "
            "created_at, updated_at) "
            "VALUES (7, 'u7', 'u7@example.com', 'x', 'admin', 1, 0, "
            "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
        )
        conn.execute(
            "INSERT INTO organizations "
            "(id, name, color, is_private, level, sort_order, owner_id, "
            "created_at, updated_at) "
            "VALUES (1, 'Org85', '#000000', 0, 0, 0, 7, "
            "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
        )
        _insert_task(
            conn,
            "task77",
            org=1,
            snapshot={
                "run": {
                    "approval_decisions": [
                        {
                            "tool_name": "execute_sql",
                            "args_hash": "a" * 16,
                            "decision": "approve",
                            "requested_at": 1000.0,
                            "decided_at": "2026-01-01T00:00:00Z",
                            "decided_by": 7,
                            "risk_level": "high",
                            "reason_code": "high_risk_tool",
                            "args_summary": ["query=[REDACTED]"],
                            "args_redacted": True,
                        },
                        {
                            "tool_name": "execute_sql",
                            "args_hash": "a" * 16,
                            "decision": "deny",
                            "requested_at": 1000.0,
                            "decided_at": "2026-01-02T00:00:00Z",
                            "decided_by": 7,
                        },
                        {
                            "tool_name": "call_api",
                            "args_hash": "b" * 16,
                            "decision": "approve",
                            "decided_at": "2026-01-03T00:00:00Z",
                            "decided_by": 7,
                        },
                        {"tool_name": "broken"},
                    ]
                }
            },
        )
        _insert_task(
            conn,
            "task-pending",
            org=1,
            snapshot={
                "run": {
                    "pending_approval": {
                        "tool_name": "execute_sql",
                        "args_hash": "e" * 16,
                        "requested_at": 5000.0,
                        "expires_at": 9000.0,
                    }
                }
            },
        )
        _insert_task(
            conn,
            "task-pending-decided",
            org=1,
            snapshot={
                "run": {
                    "pending_approval": {
                        "tool_name": "execute_sql",
                        "args_hash": "d" * 16,
                        "requested_at": 6000.0,
                    },
                    "approval_decisions": [
                        {
                            "tool_name": "execute_sql",
                            "args_hash": "d" * 16,
                            "decision": "approve",
                            "requested_at": 4000.0,
                            "decided_at": "2026-01-04T00:00:00Z",
                            "decided_by": 7,
                        }
                    ],
                }
            },
        )
        _insert_task(
            conn,
            "task-null-org",
            org=None,
            snapshot={
                "run": {
                    "approval_decisions": [
                        {
                            "tool_name": "execute_sql",
                            "args_hash": "c" * 16,
                            "decision": "approve",
                        }
                    ]
                }
            },
        )
        conn.commit()


def _decision_rows(db_path: Path):
    with sqlite3.connect(str(db_path)) as conn:
        return conn.execute(
            f"SELECT task_id, args_hash, decision, sort_epoch, tool_name, args_redacted "
            f"FROM {DECISIONS} ORDER BY args_hash"
        ).fetchall()


def _assert_upgraded(db_path: Path) -> None:
    tables = _table_names(db_path)
    assert tables >= {DECISIONS, LEASES}
    assert _columns(db_path, DECISIONS) == DECISION_COLUMNS
    assert _columns(db_path, LEASES) == LEASE_COLUMNS
    assert _index_names(db_path, DECISIONS) >= DECISION_INDEXES
    for table, index in EVAL_INDEXES:
        assert index in _index_names(db_path, table)
    task_columns = _columns(db_path, "agent_tasks")
    assert set(task_columns) >= AGENT_TASK_APPROVAL_COLUMNS
    assert _index_names(db_path, "agent_tasks") >= AGENT_TASK_APPROVAL_INDEXES
    with sqlite3.connect(str(db_path)) as conn:
        pending_columns = conn.execute(
            "SELECT approval_sort_epoch, approval_expires_epoch, approval_args_hash "
            "FROM agent_tasks WHERE id='task-pending'"
        ).fetchone()
        deduped_columns = conn.execute(
            "SELECT approval_sort_epoch, approval_expires_epoch, approval_args_hash "
            "FROM agent_tasks WHERE id='task-pending-decided'"
        ).fetchone()
        cleared_columns = conn.execute(
            "SELECT approval_sort_epoch, approval_expires_epoch, approval_args_hash "
            "FROM agent_tasks WHERE id='task77'"
        ).fetchone()
    assert pending_columns == (5000, 9000, "e" * 16)
    assert deduped_columns == (None, None, None), "同指纹已决的 pending 列必须清空（列路径去重）"
    assert cleared_columns == (None, None, None), "无 pending 的任务三列必须为 NULL"
    rows = _decision_rows(db_path)
    assert len(rows) == 3, f"回填应为 3 条（重复动作保留最新、畸形/无组织跳过），实际 {rows}"
    assert rows[0][1:4] == ("a" * 16, "deny", 1000), "重复动作必须保留最新决定"
    assert rows[1][1:4] == ("b" * 16, "approve", 1767398400), "缺 requested_at 时用 decided_at"
    assert rows[2][1:4] == ("d" * 16, "approve", 4000)
    with sqlite3.connect(str(db_path)) as conn:
        try:
            conn.execute(
                f"INSERT INTO {DECISIONS} "
                "(organization_id, user_id, task_id, args_hash, tool_name, decision, "
                "sort_epoch, args_redacted, created_at, updated_at) "
                "VALUES (1, 7, 'task77', 'd'*16, 'x', 'approve', 1.0, 1, "
                "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
            )
            conn.execute(
                f"INSERT INTO {DECISIONS} "
                "(organization_id, user_id, task_id, args_hash, tool_name, decision, "
                "sort_epoch, args_redacted, created_at, updated_at) "
                "VALUES (1, 7, 'task77', 'd'*16, 'x', 'approve', 1.0, 1, "
                "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
            )
        except sqlite3.IntegrityError:
            pass
        else:  # pragma: no cover
            raise AssertionError("uq_agent_task_approval_decisions_task_hash 未生效")
        conn.rollback()


def _assert_downgraded(db_path: Path) -> None:
    tables = _table_names(db_path)
    assert not ({DECISIONS, LEASES} & tables)
    for table, index in EVAL_INDEXES:
        assert index not in _index_names(db_path, table)
    with sqlite3.connect(str(db_path)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM agent_tasks").fetchone()[0] == 4


def test_migration_085_single_head_and_round_trip(tmp_path, monkeypatch):
    from app.core.config import settings

    db_path = tmp_path / "mig_approval_085.db"
    monkeypatch.setattr(settings, "DATABASE_URL", f"sqlite+aiosqlite:///{db_path.as_posix()}")
    cfg = _cfg()

    script = ScriptDirectory.from_config(cfg)
    heads = script.get_heads()
    assert len(heads) == 1, f"迁移必须单头，实际 {heads}"
    chain = [rev.revision for rev in script.iterate_revisions(heads[0], "base")]
    assert NEW_REV in chain and PREV_REV in chain
    assert chain.index(PREV_REV) == chain.index(NEW_REV) + 1, "085 必须紧接 084"
    assert len(NEW_REV) <= 32, "revision id 必须 <= 32（MySQL version_num VARCHAR(32)）"

    command.upgrade(cfg, PREV_REV)
    _seed_legacy(db_path)
    assert DECISIONS not in _table_names(db_path)

    command.upgrade(cfg, NEW_REV)
    _assert_upgraded(db_path)

    # 重复 upgrade 幂等（半应用/重放不重复回填）。
    command.upgrade(cfg, NEW_REV)
    _assert_upgraded(db_path)

    command.downgrade(cfg, PREV_REV)
    _assert_downgraded(db_path)
    command.downgrade(cfg, PREV_REV)

    command.upgrade(cfg, NEW_REV)
    _assert_upgraded(db_path)


def test_migration_085_backfills_across_batches(tmp_path, monkeypatch):
    """F6：回填按 id 分批（>batch_size 行也必须全部处理，不能只取首批）。"""
    from app.core.config import settings

    db_path = tmp_path / "mig_approval_085_batches.db"
    monkeypatch.setattr(settings, "DATABASE_URL", f"sqlite+aiosqlite:///{db_path.as_posix()}")
    cfg = _cfg()
    command.upgrade(cfg, PREV_REV)
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            "INSERT INTO users "
            "(id, username, email, hashed_password, role, is_active, is_superuser, "
            "created_at, updated_at) "
            "VALUES (7, 'u7', 'u7@example.com', 'x', 'admin', 1, 0, "
            "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
        )
        conn.execute(
            "INSERT INTO organizations "
            "(id, name, color, is_private, level, sort_order, owner_id, "
            "created_at, updated_at) "
            "VALUES (1, 'Org', '#000000', 0, 0, 0, 7, "
            "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
        )
        total = 1_100  # > 2 * batch_size(500)
        for index in range(total):
            if index % 2 == 0:
                snapshot = {
                    "run": {
                        "approval_decisions": [
                            {
                                "tool_name": "execute_sql",
                                "args_hash": f"{index:016x}",
                                "decision": "approve",
                                "requested_at": 1000 + index,
                            }
                        ]
                    }
                }
            else:
                snapshot = {
                    "run": {
                        "pending_approval": {
                            "tool_name": "execute_sql",
                            "args_hash": f"{index:016x}",
                            "requested_at": 2000 + index,
                        }
                    }
                }
            _insert_task(conn, f"bulk-{index:05d}", org=1, snapshot=snapshot)
        conn.commit()
    command.upgrade(cfg, NEW_REV)
    with sqlite3.connect(str(db_path)) as conn:
        assert conn.execute(f"SELECT COUNT(*) FROM {DECISIONS}").fetchone()[0] == total // 2
        pending = conn.execute(
            "SELECT COUNT(*) FROM agent_tasks WHERE approval_args_hash IS NOT NULL"
        ).fetchone()[0]
        assert pending == total // 2, f"分批回填遗漏 pending 行：{pending}"
        decisions = conn.execute(
            "SELECT COUNT(*) FROM agent_tasks WHERE id LIKE 'bulk-%'"
        ).fetchone()[0]
        assert decisions == total


def test_orm_create_all_matches_migration_085(tmp_path):
    from app.models import Base

    db_path = tmp_path / "orm_parity_085.db"
    engine = sa.create_engine(f"sqlite:///{db_path.as_posix()}")
    try:
        Base.metadata.create_all(engine)
    finally:
        engine.dispose()
    assert _columns(db_path, DECISIONS) == DECISION_COLUMNS
    assert _columns(db_path, LEASES) == LEASE_COLUMNS
    assert _index_names(db_path, DECISIONS) >= DECISION_INDEXES
    for table, index in EVAL_INDEXES:
        assert index in _index_names(db_path, table)


def test_approval_decision_model_matches_migration_085():
    from app.models.agent_task import AgentTaskApprovalDecision
    from app.models.workflow_trigger import WorkflowSchedulerLease

    table = AgentTaskApprovalDecision.__table__
    assert set(table.columns.keys()) == set(DECISION_COLUMNS)
    assert {index.name for index in table.indexes} >= DECISION_INDEXES
    unique_names = {
        constraint.name
        for constraint in table.constraints
        if isinstance(constraint, sa.UniqueConstraint)
    }
    assert "uq_agent_task_approval_decisions_task_hash" in unique_names
    assert table.c.sort_epoch.nullable is False
    assert isinstance(table.c.sort_epoch.type, sa.BigInteger)
    assert isinstance(table.c.requested_at_epoch.type, sa.BigInteger)
    assert isinstance(table.c.expires_at_epoch.type, sa.BigInteger)
    assert table.c.organization_id.nullable is False

    from app.models.agent_task import AgentTask

    assert set(AgentTask.__table__.columns.keys()) >= AGENT_TASK_APPROVAL_COLUMNS
    assert {index.name for index in AgentTask.__table__.indexes} >= AGENT_TASK_APPROVAL_INDEXES

    lease = WorkflowSchedulerLease.__table__
    assert set(lease.columns.keys()) == set(LEASE_COLUMNS)
    assert lease.c.expires_at.nullable is True
    assert isinstance(lease.c.expires_at.type, sa.DateTime)
    assert datetime(2026, 1, 1)  # 明确 datetime 类型可用（避免误用字符串列）

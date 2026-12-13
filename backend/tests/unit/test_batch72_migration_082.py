"""迁移 082（工作流原生触发器）。

覆盖：单头且紧接 081；两表结构（列/可空/类型）、索引、唯一约束；重复 upgrade
幂等；downgrade 只回收本迁移对象且保留存量数据；可再次升级；ORM create_all
与 alembic 两条建库路径同形。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import sqlalchemy as sa
from alembic.config import Config
from alembic.script import ScriptDirectory

from alembic import command

BACKEND_ROOT = Path(__file__).resolve().parents[2]
PREV_REV = "081_workflow_execution_depth"
NEW_REV = "082_workflow_triggers"
TRIGGERS = "workflow_triggers"
RUNS = "workflow_trigger_runs"

TRIGGER_COLUMNS: dict[str, tuple[str, int]] = {
    "id": ("INTEGER", 1),
    "organization_id": ("INTEGER", 1),
    "workflow_id": ("INTEGER", 1),
    "workflow_version_id": ("INTEGER", 0),
    "type": ("VARCHAR(20)", 1),
    "cron": ("VARCHAR(100)", 0),
    "timezone": ("VARCHAR(64)", 1),
    "webhook_token_hash": ("VARCHAR(64)", 0),
    "webhook_token_hint": ("VARCHAR(16)", 0),
    "secret_hash": ("VARCHAR(64)", 0),
    "secret_encrypted": ("TEXT", 0),
    "input_mapping_json": ("JSON", 0),
    "enabled": ("BOOLEAN", 1),
    "next_run_at": ("DATETIME", 0),
    "last_run_at": ("DATETIME", 0),
    "last_status": ("VARCHAR(20)", 0),
    "created_by": ("INTEGER", 1),
    "created_at": ("DATETIME", 1),
    "updated_at": ("DATETIME", 1),
}
RUN_COLUMNS: dict[str, tuple[str, int]] = {
    "id": ("INTEGER", 1),
    "trigger_id": ("INTEGER", 1),
    "execution_id": ("INTEGER", 0),
    "status": ("VARCHAR(20)", 1),
    "scheduled_for": ("DATETIME", 0),
    "replay_key": ("VARCHAR(128)", 0),
    "attempts": ("INTEGER", 1),
    "is_test": ("BOOLEAN", 1),
    "error": ("TEXT", 0),
    "started_at": ("DATETIME", 0),
    "finished_at": ("DATETIME", 0),
    "created_at": ("DATETIME", 1),
}
TRIGGER_INDEXES = {"ix_workflow_triggers_enabled_next_run", "ix_workflow_triggers_workflow"}
RUN_INDEXES = {"ix_workflow_trigger_runs_trigger_created", "ix_workflow_trigger_runs_status"}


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


def _seed_legacy(db_path: Path) -> None:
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
            "VALUES (1, 'Org72', '#000000', 0, 0, 0, 7, "
            "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
        )
        conn.execute(
            "INSERT INTO workflows "
            "(id, name, description, flow_data, is_active, organization_id, created_by, "
            "created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)",
            (72, "wf72", "legacy", '{"nodes": [], "edges": []}', 1, 1, 7),
        )
        conn.commit()


def _legacy_workflow(db_path: Path):
    with sqlite3.connect(str(db_path)) as conn:
        return conn.execute("SELECT id, name, is_active FROM workflows WHERE id=72").fetchone()


def _assert_upgraded(db_path: Path) -> None:
    tables = _table_names(db_path)
    assert TRIGGERS in tables and RUNS in tables
    assert _columns(db_path, TRIGGERS) == TRIGGER_COLUMNS
    assert _columns(db_path, RUNS) == RUN_COLUMNS
    assert _index_names(db_path, TRIGGERS) >= TRIGGER_INDEXES
    assert _index_names(db_path, RUNS) >= RUN_INDEXES
    assert _legacy_workflow(db_path) == (72, "wf72", 1)

    with sqlite3.connect(str(db_path)) as conn:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute(
            "INSERT INTO workflow_triggers "
            "(id, organization_id, workflow_id, type, cron, timezone, enabled, created_by, "
            "created_at, updated_at) "
            "VALUES (7201, 1, 72, 'schedule', '*/5 * * * *', 'UTC', 1, 7, "
            "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
        )
        conn.execute(
            "INSERT INTO workflow_trigger_runs "
            "(trigger_id, status, scheduled_for, attempts, is_test, created_at) "
            "VALUES (7201, 'running', '2026-01-01 00:00:00', 1, 0, CURRENT_TIMESTAMP)"
        )
        # (trigger_id, scheduled_for) 唯一：同一调度时刻只允许一行。
        try:
            conn.execute(
                "INSERT INTO workflow_trigger_runs "
                "(trigger_id, status, scheduled_for, attempts, is_test, created_at) "
                "VALUES (7201, 'running', '2026-01-01 00:00:00', 1, 0, CURRENT_TIMESTAMP)"
            )
        except sqlite3.IntegrityError:
            pass
        else:  # pragma: no cover
            raise AssertionError("uq_workflow_trigger_runs_trigger_scheduled 未生效")
        # webhook 运行 scheduled_for=NULL 可多行；replay_key 唯一防重放。
        conn.execute(
            "INSERT INTO workflow_trigger_runs "
            "(trigger_id, status, scheduled_for, replay_key, attempts, is_test, created_at) "
            "VALUES (7201, 'success', NULL, 'replay-1', 1, 0, CURRENT_TIMESTAMP)"
        )
        conn.execute(
            "INSERT INTO workflow_trigger_runs "
            "(trigger_id, status, scheduled_for, replay_key, attempts, is_test, created_at) "
            "VALUES (7201, 'success', NULL, 'replay-2', 1, 0, CURRENT_TIMESTAMP)"
        )
        try:
            conn.execute(
                "INSERT INTO workflow_trigger_runs "
                "(trigger_id, status, scheduled_for, replay_key, attempts, is_test, created_at) "
                "VALUES (7201, 'success', NULL, 'replay-2', 1, 0, CURRENT_TIMESTAMP)"
            )
        except sqlite3.IntegrityError:
            pass
        else:  # pragma: no cover
            raise AssertionError("uq_workflow_trigger_runs_trigger_replay 未生效")
        # token hash 唯一（同 token 不允许挂到两个触发器）。
        conn.execute(
            "INSERT INTO workflow_triggers "
            "(id, organization_id, workflow_id, type, timezone, webhook_token_hash, enabled, "
            "created_by, created_at, updated_at) "
            "VALUES (7202, 1, 72, 'webhook', 'UTC', 'hash-1', 1, 7, "
            "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
        )
        try:
            conn.execute(
                "INSERT INTO workflow_triggers "
                "(id, organization_id, workflow_id, type, timezone, webhook_token_hash, enabled, "
                "created_by, created_at, updated_at) "
                "VALUES (7203, 1, 72, 'webhook', 'UTC', 'hash-1', 1, 7, "
                "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
            )
        except sqlite3.IntegrityError:
            pass
        else:  # pragma: no cover
            raise AssertionError("uq_workflow_triggers_token_hash 未生效")
        conn.rollback()


def _assert_downgraded(db_path: Path) -> None:
    tables = _table_names(db_path)
    assert TRIGGERS not in tables and RUNS not in tables
    assert _legacy_workflow(db_path) == (72, "wf72", 1)


def test_migration_082_single_head_and_round_trip(tmp_path, monkeypatch):
    from app.core.config import settings

    db_path = tmp_path / "mig_workflow_triggers_082.db"
    monkeypatch.setattr(settings, "DATABASE_URL", f"sqlite+aiosqlite:///{db_path.as_posix()}")
    cfg = _cfg()

    script = ScriptDirectory.from_config(cfg)
    heads = script.get_heads()
    assert len(heads) == 1, f"迁移必须单头，实际 {heads}"
    chain = [rev.revision for rev in script.iterate_revisions(heads[0], "base")]
    assert NEW_REV in chain and PREV_REV in chain
    assert chain.index(PREV_REV) == chain.index(NEW_REV) + 1, "082 必须紧接 081"
    assert len(NEW_REV) <= 32, "revision id 必须 <= 32（MySQL version_num VARCHAR(32)）"

    command.upgrade(cfg, PREV_REV)
    _seed_legacy(db_path)
    assert TRIGGERS not in _table_names(db_path)

    command.upgrade(cfg, NEW_REV)
    _assert_upgraded(db_path)

    # 重复 upgrade 幂等（MySQL 半应用后重放）。
    command.upgrade(cfg, NEW_REV)
    _assert_upgraded(db_path)

    command.downgrade(cfg, PREV_REV)
    _assert_downgraded(db_path)
    # 重复 downgrade 安全。
    command.downgrade(cfg, PREV_REV)

    command.upgrade(cfg, NEW_REV)
    _assert_upgraded(db_path)


def test_orm_create_all_matches_migration_082(tmp_path):
    from app.models import Base

    db_path = tmp_path / "orm_parity_082.db"
    engine = sa.create_engine(f"sqlite:///{db_path.as_posix()}")
    try:
        Base.metadata.create_all(engine)
    finally:
        engine.dispose()
    assert _columns(db_path, TRIGGERS) == TRIGGER_COLUMNS
    assert _columns(db_path, RUNS) == RUN_COLUMNS


def test_workflow_trigger_models_match_migration_082():
    from app.models.workflow_trigger import WorkflowTrigger, WorkflowTriggerRun

    trigger_table = WorkflowTrigger.__table__
    assert set(trigger_table.columns.keys()) == set(TRIGGER_COLUMNS), "ORM 与迁移列不一致"
    assert {index.name for index in trigger_table.indexes} >= TRIGGER_INDEXES
    unique_names = {
        constraint.name
        for constraint in trigger_table.constraints
        if isinstance(constraint, sa.UniqueConstraint)
    }
    assert "uq_workflow_triggers_token_hash" in unique_names
    assert trigger_table.c.created_at.server_default is None

    run_table = WorkflowTriggerRun.__table__
    assert set(run_table.columns.keys()) == set(RUN_COLUMNS), "ORM 与迁移列不一致"
    assert {index.name for index in run_table.indexes} >= RUN_INDEXES
    unique_names = {
        constraint.name
        for constraint in run_table.constraints
        if isinstance(constraint, sa.UniqueConstraint)
    }
    assert {
        "uq_workflow_trigger_runs_trigger_scheduled",
        "uq_workflow_trigger_runs_trigger_replay",
    } <= unique_names

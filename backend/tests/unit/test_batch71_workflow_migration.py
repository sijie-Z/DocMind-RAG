"""迁移 081（工作流执行深度：checkpoint/恢复令牌/节点运行记录）。

覆盖：单头且紧接 080；upgrade 新增列可空、历史行零回填；``workflow_node_runs``
建表、``(execution_id,node_id,attempt)`` 唯一、按执行/状态索引；重复 upgrade
幂等；downgrade 只删本迁移对象并保留存量数据；可再次升级；ORM 元数据一致。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import sqlalchemy as sa
from alembic.config import Config
from alembic.script import ScriptDirectory

from alembic import command

BACKEND_ROOT = Path(__file__).resolve().parents[2]
PREV_REV = "080_batch68_identity"
NEW_REV = "081_workflow_execution_depth"
EXECUTIONS = "workflow_executions"
NODE_RUNS = "workflow_node_runs"

EXECUTION_COLUMNS = (
    "checkpoint_json",
    "resume_token",
    "checkpoint_version",
    "parent_execution_id",
)
NODE_RUN_COLUMNS: dict[str, tuple[str, int]] = {
    "id": ("INTEGER", 1),
    "execution_id": ("INTEGER", 1),
    "workflow_id": ("INTEGER", 0),
    "node_id": ("VARCHAR(100)", 1),
    "node_type": ("VARCHAR(50)", 1),
    "attempt": ("INTEGER", 1),
    "status": ("VARCHAR(20)", 1),
    "idempotency_key": ("VARCHAR(128)", 0),
    "output_json": ("JSON", 0),
    "state_updates_json": ("JSON", 0),
    "error_message": ("TEXT", 0),
    "started_at": ("DATETIME", 0),
    "completed_at": ("DATETIME", 0),
    "duration_ms": ("INTEGER", 0),
    "created_at": ("DATETIME", 1),
}
EXECUTION_INDEXES = (
    "ix_workflow_executions_status_created",
    "ix_workflow_executions_resume_token",
)
NODE_RUN_INDEXES = (
    "ix_workflow_node_runs_execution_status",
    "ix_workflow_node_runs_execution_node",
)
UNIQUE_NAME = "uq_workflow_node_runs_execution_node_attempt"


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
            "INSERT INTO workflows "
            "(id, name, description, flow_data, is_active, organization_id, created_by, "
            "created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)",
            (71, "wf71", "legacy", '{"nodes": [], "edges": []}', 1, 1, 7),
        )
        conn.execute(
            "INSERT INTO workflow_executions "
            "(id, workflow_id, status, input_data, created_at) "
            "VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)",
            (701, 71, "completed", '{"text": "legacy"}'),
        )
        conn.commit()


def _legacy_rows(db_path: Path):
    with sqlite3.connect(str(db_path)) as conn:
        workflow = conn.execute("SELECT id, name FROM workflows WHERE id=71").fetchone()
        execution = conn.execute(
            "SELECT id, workflow_id, status, input_data, checkpoint_json, resume_token, "
            "checkpoint_version, parent_execution_id FROM workflow_executions WHERE id=701"
        ).fetchone()
    return workflow, execution


def _assert_upgraded(db_path: Path) -> None:
    assert NODE_RUNS in _table_names(db_path)
    execution_columns = _columns(db_path, EXECUTIONS)
    for column in EXECUTION_COLUMNS:
        assert column in execution_columns, f"workflow_executions.{column} 未创建"
        assert execution_columns[column][1] == 0, f"{column} 必须可空（历史行零回填）"
    assert set(EXECUTION_INDEXES) <= _index_names(db_path, EXECUTIONS)

    node_columns = _columns(db_path, NODE_RUNS)
    for name, (column_type, notnull) in NODE_RUN_COLUMNS.items():
        assert name in node_columns, f"workflow_node_runs.{name} 未创建"
        assert node_columns[name] == (column_type, notnull), (name, node_columns[name])
    assert set(NODE_RUN_INDEXES) <= _index_names(db_path, NODE_RUNS)

    workflow, execution = _legacy_rows(db_path)
    assert workflow == (71, "wf71")
    assert execution[:4] == (701, 71, "completed", '{"text": "legacy"}')
    assert execution[4:] == (None, None, None, None), "历史执行行被回填"

    with sqlite3.connect(str(db_path)) as conn:
        conn.execute("DELETE FROM workflow_node_runs WHERE execution_id=701")
        conn.execute(
            "INSERT INTO workflow_node_runs "
            "(execution_id, workflow_id, node_id, node_type, attempt, status, created_at) "
            "VALUES (701, 71, 'in1', 'input', 1, 'completed', CURRENT_TIMESTAMP)"
        )
        try:
            conn.execute(
                "INSERT INTO workflow_node_runs "
                "(execution_id, workflow_id, node_id, node_type, attempt, status, created_at) "
                "VALUES (701, 71, 'in1', 'input', 1, 'completed', CURRENT_TIMESTAMP)"
            )
        except sqlite3.IntegrityError:
            pass
        else:  # pragma: no cover
            raise AssertionError("(execution_id,node_id,attempt) 唯一约束未生效")
        # 同节点不同 attempt 合法（重试/循环）。
        conn.execute(
            "INSERT INTO workflow_node_runs "
            "(execution_id, workflow_id, node_id, node_type, attempt, status, created_at) "
            "VALUES (701, 71, 'in1', 'input', 2, 'completed', CURRENT_TIMESTAMP)"
        )
        conn.commit()


def _assert_downgraded(db_path: Path) -> None:
    assert NODE_RUNS not in _table_names(db_path)
    execution_columns = _columns(db_path, EXECUTIONS)
    for column in EXECUTION_COLUMNS:
        assert column not in execution_columns
    for index in EXECUTION_INDEXES:
        assert index not in _index_names(db_path, EXECUTIONS)
    with sqlite3.connect(str(db_path)) as conn:
        row = conn.execute(
            "SELECT id, workflow_id, status, input_data FROM workflow_executions WHERE id=701"
        ).fetchone()
    assert row == (701, 71, "completed", '{"text": "legacy"}')


def test_migration_081_single_head_and_round_trip(tmp_path, monkeypatch):
    from app.core.config import settings

    db_path = tmp_path / "mig_workflow_depth_081.db"
    monkeypatch.setattr(settings, "DATABASE_URL", f"sqlite+aiosqlite:///{db_path.as_posix()}")
    cfg = _cfg()

    script = ScriptDirectory.from_config(cfg)
    heads = script.get_heads()
    assert len(heads) == 1, f"迁移必须单头，实际 {heads}"
    chain = [rev.revision for rev in script.iterate_revisions(heads[0], "base")]
    assert NEW_REV in chain
    assert PREV_REV in chain
    assert chain.index(PREV_REV) == chain.index(NEW_REV) + 1, "081 必须紧接 080"
    assert len(NEW_REV) <= 32, "revision id 必须 <= 32（MySQL version_num VARCHAR(32)）"

    command.upgrade(cfg, PREV_REV)
    _seed_legacy(db_path)
    baseline_execution_columns = _columns(db_path, EXECUTIONS)
    baseline_indexes = _index_names(db_path, EXECUTIONS)

    command.upgrade(cfg, NEW_REV)
    _assert_upgraded(db_path)

    # 重复 upgrade 幂等（MySQL 半应用后重放）。
    command.upgrade(cfg, NEW_REV)
    _assert_upgraded(db_path)

    command.downgrade(cfg, PREV_REV)
    _assert_downgraded(db_path)
    # 本迁移之外的对象原样保留。
    assert set(_columns(db_path, EXECUTIONS)) == set(baseline_execution_columns)
    assert _index_names(db_path, EXECUTIONS) == baseline_indexes
    # 重复 downgrade 安全。
    command.downgrade(cfg, PREV_REV)

    command.upgrade(cfg, NEW_REV)
    _assert_upgraded(db_path)


def test_orm_create_all_node_runs_matches_migration_columns(tmp_path):
    """create_all 与 alembic 两条建库路径的 workflow_node_runs 必须同形（含 NOT NULL）。"""
    from app.models import Base

    db_path = tmp_path / "orm_parity_081.db"
    engine = sa.create_engine(f"sqlite:///{db_path.as_posix()}")
    try:
        Base.metadata.create_all(engine)
    finally:
        engine.dispose()
    assert _columns(db_path, NODE_RUNS) == NODE_RUN_COLUMNS


def test_workflow_models_match_migration_081():
    from app.models.workflow import WorkflowExecution, WorkflowNodeRun

    execution_table = WorkflowExecution.__table__
    for column in EXECUTION_COLUMNS:
        assert column in execution_table.columns, f"ORM 缺少 {column}"
        assert not execution_table.c[column].foreign_keys, f"{column} 应为软引用"
        assert execution_table.c[column].server_default is None
    assert "ix_workflow_executions_status_created" in {
        index.name for index in execution_table.indexes
    }

    table = WorkflowNodeRun.__table__
    assert set(table.columns.keys()) == set(NODE_RUN_COLUMNS), "ORM 与迁移列不一致"
    unique_constraints = {
        constraint.name
        for constraint in table.constraints
        if isinstance(constraint, sa.UniqueConstraint)
    }
    assert UNIQUE_NAME in unique_constraints
    assert set(NODE_RUN_INDEXES) == {index.name for index in table.indexes}
    assert table.c.created_at.server_default is None

"""迁移 084（多 Agent 编排深度）。

覆盖：单头且紧接 083；两张新表结构（列/可空/类型）、索引、唯一约束；重复
upgrade 幂等；downgrade 只回收本迁移对象且保留存量数据；可再次升级；ORM
create_all 与 alembic 两条建库路径同形；父/子唯一键与模板名唯一键生效。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import sqlalchemy as sa
from alembic.config import Config
from alembic.script import ScriptDirectory

from alembic import command

BACKEND_ROOT = Path(__file__).resolve().parents[2]
PREV_REV = "083_eval_platform"
NEW_REV = "084_multi_agent_orchestration"
SUBAGENT_RUNS = "agent_subagent_runs"
TEAM_TEMPLATES = "agent_team_templates"
NEW_TABLES = {SUBAGENT_RUNS, TEAM_TEMPLATES}

SUBAGENT_COLUMNS: dict[str, tuple[str, int]] = {
    "id": ("INTEGER", 1),
    "organization_id": ("INTEGER", 1),
    "parent_run_id": ("VARCHAR(64)", 1),
    "child_task_id": ("VARCHAR(64)", 1),
    "child_run_id": ("VARCHAR(36)", 1),
    "role": ("VARCHAR(64)", 0),
    "role_json": ("JSON", 0),
    "task": ("TEXT", 1),
    "status": ("VARCHAR(20)", 1),
    "context_mode": ("VARCHAR(20)", 1),
    "depth": ("INTEGER", 1),
    "depends_on_json": ("JSON", 0),
    "model": ("VARCHAR(100)", 0),
    "budget_tokens": ("INTEGER", 0),
    "tokens_in": ("INTEGER", 0),
    "tokens_out": ("INTEGER", 0),
    "cost_usd": ("FLOAT", 0),
    "latency_ms": ("INTEGER", 0),
    "result_summary": ("TEXT", 0),
    "error_type": ("VARCHAR(50)", 0),
    "error_message": ("TEXT", 0),
    "lease_owner": ("VARCHAR(64)", 0),
    "lease_expires_at": ("DATETIME", 0),
    "started_at": ("DATETIME", 0),
    "finished_at": ("DATETIME", 0),
    "created_at": ("DATETIME", 1),
    "updated_at": ("DATETIME", 1),
}
TEMPLATE_COLUMNS: dict[str, tuple[str, int]] = {
    "id": ("INTEGER", 1),
    "organization_id": ("INTEGER", 1),
    "name": ("VARCHAR(100)", 1),
    "description": ("TEXT", 0),
    "roles_json": ("JSON", 1),
    "created_by": ("INTEGER", 0),
    "created_at": ("DATETIME", 1),
    "updated_at": ("DATETIME", 1),
}
COLUMN_MAP = {SUBAGENT_RUNS: SUBAGENT_COLUMNS, TEAM_TEMPLATES: TEMPLATE_COLUMNS}
INDEX_MAP = {
    SUBAGENT_RUNS: {
        "ix_agent_subagent_runs_parent_status",
        "ix_agent_subagent_runs_org_created",
        "ix_agent_subagent_runs_child_run",
    },
    TEAM_TEMPLATES: {"ix_agent_team_templates_org_created"},
}
UNIQUE_CONSTRAINTS = {
    SUBAGENT_RUNS: "uq_agent_subagent_runs_parent_child",
    TEAM_TEMPLATES: "uq_agent_team_templates_org_name",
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
            "VALUES (1, 'Org84', '#000000', 0, 0, 0, 7, "
            "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
        )
        conn.commit()


def _legacy_org(db_path: Path):
    with sqlite3.connect(str(db_path)) as conn:
        return conn.execute("SELECT id, name FROM organizations WHERE id=1").fetchone()


def _insert_subagent(conn, row_id: int, child_id: str, *, status: str = "completed") -> None:
    conn.execute(
        "INSERT INTO agent_subagent_runs "
        "(id, organization_id, parent_run_id, child_task_id, child_run_id, task, "
        "status, context_mode, depth, created_at, updated_at) "
        "VALUES (?, 1, 'parent-1', ?, ?, 'do work', ?, 'isolated', 1, "
        "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)",
        (row_id, child_id, f"child-run-{row_id}", status),
    )


def _assert_upgraded(db_path: Path) -> None:
    tables = _table_names(db_path)
    assert tables >= NEW_TABLES
    for table, expected in COLUMN_MAP.items():
        assert _columns(db_path, table) == expected, f"{table} 列不一致"
    for table, indexes in INDEX_MAP.items():
        assert _index_names(db_path, table) >= indexes
    assert _legacy_org(db_path) == (1, "Org84")

    with sqlite3.connect(str(db_path)) as conn:
        conn.execute("PRAGMA foreign_keys=ON")
        _insert_subagent(conn, 8401, "task-a")
        # (parent_run_id, child_task_id) 唯一：恢复/重放不得重复插入。
        try:
            _insert_subagent(conn, 8402, "task-a")
        except sqlite3.IntegrityError:
            pass
        else:  # pragma: no cover
            raise AssertionError("uq_agent_subagent_runs_parent_child 未生效")
        # 不同父 run 允许同名子任务 id。
        conn.execute(
            "INSERT INTO agent_subagent_runs "
            "(id, organization_id, parent_run_id, child_task_id, child_run_id, task, "
            "status, context_mode, depth, created_at, updated_at) "
            "VALUES (8403, 1, 'parent-2', 'task-a', 'child-run-8403', 'do work', "
            "'pending', 'summary', 2, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
        )
        conn.execute(
            "INSERT INTO agent_team_templates "
            "(id, organization_id, name, roles_json, created_by, created_at, updated_at) "
            "VALUES (8411, 1, 'tpl', '[]', 7, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
        )
        # (organization_id, name) 唯一。
        try:
            conn.execute(
                "INSERT INTO agent_team_templates "
                "(id, organization_id, name, roles_json, created_by, created_at, updated_at) "
                "VALUES (8412, 1, 'tpl', '[]', 7, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
            )
        except sqlite3.IntegrityError:
            pass
        else:  # pragma: no cover
            raise AssertionError("uq_agent_team_templates_org_name 未生效")
        conn.rollback()


def _assert_downgraded(db_path: Path) -> None:
    tables = _table_names(db_path)
    assert not (NEW_TABLES & tables)
    assert _legacy_org(db_path) == (1, "Org84")


def test_migration_084_single_head_and_round_trip(tmp_path, monkeypatch):
    from app.core.config import settings

    db_path = tmp_path / "mig_multi_agent_084.db"
    monkeypatch.setattr(settings, "DATABASE_URL", f"sqlite+aiosqlite:///{db_path.as_posix()}")
    cfg = _cfg()

    script = ScriptDirectory.from_config(cfg)
    heads = script.get_heads()
    assert len(heads) == 1, f"迁移必须单头，实际 {heads}"
    chain = [rev.revision for rev in script.iterate_revisions(heads[0], "base")]
    assert NEW_REV in chain and PREV_REV in chain
    assert chain.index(PREV_REV) == chain.index(NEW_REV) + 1, "084 必须紧接 083"
    assert len(NEW_REV) <= 32, "revision id 必须 <= 32（MySQL version_num VARCHAR(32)）"

    command.upgrade(cfg, PREV_REV)
    _seed_legacy(db_path)
    assert not (NEW_TABLES & _table_names(db_path))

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


def test_orm_create_all_matches_migration_084(tmp_path):
    from app.models import Base

    db_path = tmp_path / "orm_parity_084.db"
    engine = sa.create_engine(f"sqlite:///{db_path.as_posix()}")
    try:
        Base.metadata.create_all(engine)
    finally:
        engine.dispose()
    for table, expected in COLUMN_MAP.items():
        assert _columns(db_path, table) == expected, f"{table} ORM/migration 列不一致"
    for table, indexes in INDEX_MAP.items():
        assert _index_names(db_path, table) >= indexes


def test_multi_agent_models_match_migration_084():
    from app.models.multi_agent import AgentSubagentRun, AgentTeamTemplate

    model_map = {SUBAGENT_RUNS: AgentSubagentRun, TEAM_TEMPLATES: AgentTeamTemplate}
    for table_name, model in model_map.items():
        table = model.__table__
        assert set(table.columns.keys()) == set(COLUMN_MAP[table_name]), (
            f"{table_name} ORM 与迁移列不一致"
        )
        assert {index.name for index in table.indexes} >= INDEX_MAP.get(table_name, set())
        assert table.c.created_at.server_default is None
        unique_names = {
            constraint.name
            for constraint in table.constraints
            if isinstance(constraint, sa.UniqueConstraint)
        }
        assert UNIQUE_CONSTRAINTS[table_name] in unique_names

    subagent = AgentSubagentRun.__table__
    org_fk = next(iter(subagent.c.organization_id.foreign_keys), None)
    assert org_fk is not None
    assert org_fk.target_fullname == "organizations.id"
    template = AgentTeamTemplate.__table__
    creator_fk = next(iter(template.c.created_by.foreign_keys), None)
    assert creator_fk is not None
    assert creator_fk.target_fullname == "users.id"

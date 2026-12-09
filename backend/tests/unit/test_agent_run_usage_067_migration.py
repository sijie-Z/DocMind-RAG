"""迁移 067（agent_tasks 成本聚合列 + 组织索引）单头/往返/幂等/模型一致性。

覆盖：067 是唯一 head 且紧接 066；upgrade 在 SQLite 上新增四个可空列与三个
复合索引（列顺序符合设计），历史行保持 NULL；重复 upgrade 幂等；downgrade
只删本迁移的列/索引，存量 ``ix_agent_tasks_user_org_created`` 与数据行保留；
重复 downgrade 安全、可再次升级；ORM 元数据与迁移列/索引一致。
"""

from __future__ import annotations

import importlib.util
import sqlite3
from pathlib import Path

import sqlalchemy as sa
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory

from alembic import command

BACKEND_ROOT = Path(__file__).resolve().parents[2]
PREV_REV = "066_perf_composite_indexes"
NEW_REV = "067_agent_run_usage"
TABLE = "agent_tasks"

NEW_COLUMNS: dict[str, str] = {
    "total_tokens": "INTEGER",
    "cost_usd": "FLOAT",
    "primary_model": "VARCHAR(100)",
    "usage_by_model": "JSON",
}

EXPECTED_INDEXES: dict[str, tuple[str, ...]] = {
    "ix_agent_tasks_org_created": ("organization_id", "created_at", "id"),
    "ix_agent_tasks_org_status_created": (
        "organization_id",
        "status",
        "created_at",
        "id",
    ),
    "ix_agent_tasks_org_model_created": (
        "organization_id",
        "primary_model",
        "created_at",
        "id",
    ),
}

PREEXISTING_INDEX = "ix_agent_tasks_user_org_created"


def _cfg() -> Config:
    cfg = Config(str(BACKEND_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND_ROOT / "alembic"))
    return cfg


def _columns(db_path: Path) -> dict[str, tuple[str, int]]:
    with sqlite3.connect(str(db_path)) as conn:
        rows = conn.execute(f"PRAGMA table_info({TABLE})").fetchall()
    return {row[1]: (str(row[2]).upper(), int(row[3])) for row in rows}


def _index_names(db_path: Path) -> set[str]:
    with sqlite3.connect(str(db_path)) as conn:
        return {row[1] for row in conn.execute(f"PRAGMA index_list({TABLE})").fetchall()}


def _index_columns(db_path: Path, index_name: str) -> tuple[str, ...]:
    with sqlite3.connect(str(db_path)) as conn:
        rows = conn.execute(f"PRAGMA index_info({index_name})").fetchall()
    return tuple(row[2] for row in sorted(rows))


def _seed_legacy_row(db_path: Path) -> None:
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            f"INSERT INTO {TABLE} "
            "(id, user_id, status, query, completed_steps, progress, retry_count, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)",
            ("legacy001", 7, "PENDING", "legacy query text", 0, 0.0, 0),
        )
        conn.commit()


def _legacy_row(db_path: Path) -> tuple:
    with sqlite3.connect(str(db_path)) as conn:
        return conn.execute(
            f"SELECT id, query, total_tokens, cost_usd, primary_model, usage_by_model "
            f"FROM {TABLE} WHERE id = ?",
            ("legacy001",),
        ).fetchone()


def _legacy_base_row(db_path: Path) -> tuple:
    """降级后新列已不存在：只读升级前就有的列验证数据未丢。"""
    with sqlite3.connect(str(db_path)) as conn:
        return conn.execute(
            f"SELECT id, query FROM {TABLE} WHERE id = ?", ("legacy001",)
        ).fetchone()


def _load_migration_module():
    path = BACKEND_ROOT / "alembic" / "versions" / "067_agent_run_usage.py"
    spec = importlib.util.spec_from_file_location("migration_067_agent_run_usage", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run_migration_fn(fn, db_path: Path) -> None:
    engine = sa.create_engine(f"sqlite:///{db_path.as_posix()}")
    try:
        with engine.begin() as conn:
            ctx = MigrationContext.configure(conn)
            with Operations.context(ctx):
                fn()
    finally:
        engine.dispose()


def _assert_upgraded(db_path: Path) -> None:
    columns = _columns(db_path)
    for name, column_type in NEW_COLUMNS.items():
        assert name in columns, f"{name} 列未创建"
        assert columns[name][1] == 0, f"{name} 必须可空（历史行不回填）"
        assert columns[name][0] == column_type, (name, columns[name][0], column_type)
    indexes = _index_names(db_path)
    for index_name, expected_columns in EXPECTED_INDEXES.items():
        assert index_name in indexes, f"{index_name} 未创建"
        assert _index_columns(db_path, index_name) == expected_columns, (
            index_name,
            _index_columns(db_path, index_name),
            expected_columns,
        )
    assert PREEXISTING_INDEX in indexes, "批次四十九存量索引被误删/未保留"


def _assert_downgraded(db_path: Path) -> None:
    columns = _columns(db_path)
    for name in NEW_COLUMNS:
        assert name not in columns, f"{name} 列未被删除"
    indexes = _index_names(db_path)
    for index_name in EXPECTED_INDEXES:
        assert index_name not in indexes, f"{index_name} 未被删除"
    assert PREEXISTING_INDEX in indexes, "downgrade 不得删除存量索引"


def test_migration_067_single_head_and_round_trip(tmp_path, monkeypatch):
    from app.core.config import settings

    db_path = tmp_path / "mig_agent_run_usage_067.db"
    monkeypatch.setattr(settings, "DATABASE_URL", f"sqlite+aiosqlite:///{db_path.as_posix()}")
    cfg = _cfg()

    script = ScriptDirectory.from_config(cfg)
    heads = script.get_heads()
    # 批次五十一的 068 已接在 067 之后，故此处只断言全局单头且 067 仍在主链上。
    assert len(heads) == 1, f"迁移必须单头，实际 {heads}"
    chain = [rev.revision for rev in script.iterate_revisions(heads[0], "base")]
    assert NEW_REV in chain, "067 必须在迁移主链上"
    assert chain.index(PREV_REV) == chain.index(NEW_REV) + 1, "067 必须紧接 066"
    assert len(NEW_REV) <= 32, "revision id 必须 <= 32（MySQL version_num VARCHAR(32)）"

    command.upgrade(cfg, PREV_REV)
    _seed_legacy_row(db_path)

    command.upgrade(cfg, NEW_REV)
    _assert_upgraded(db_path)
    legacy = _legacy_row(db_path)
    assert legacy[0] == "legacy001" and legacy[1] == "legacy query text"
    assert legacy[2:] == (None, None, None, None), "历史行新列必须保持 NULL（不回填）"

    command.upgrade(cfg, NEW_REV)
    _assert_upgraded(db_path)

    command.downgrade(cfg, PREV_REV)
    _assert_downgraded(db_path)
    assert _legacy_base_row(db_path) == ("legacy001", "legacy query text"), "downgrade 不得丢数据"

    command.downgrade(cfg, PREV_REV)
    command.upgrade(cfg, NEW_REV)
    _assert_upgraded(db_path)


def test_migration_067_direct_upgrade_downgrade_idempotent(tmp_path, monkeypatch):
    from app.core.config import settings

    db_path = tmp_path / "mig_agent_run_usage_067_idempotent.db"
    monkeypatch.setattr(settings, "DATABASE_URL", f"sqlite+aiosqlite:///{db_path.as_posix()}")
    cfg = _cfg()
    command.upgrade(cfg, PREV_REV)
    command.upgrade(cfg, NEW_REV)

    module = _load_migration_module()
    # 模拟 MySQL DDL 半应用 / 重复执行：直接重复调用迁移函数。
    _run_migration_fn(module.upgrade, db_path)
    _run_migration_fn(module.upgrade, db_path)
    _assert_upgraded(db_path)
    _run_migration_fn(module.downgrade, db_path)
    _run_migration_fn(module.downgrade, db_path)
    _assert_downgraded(db_path)

    # 列/索引已缺失但版本仍停在 067：alembic downgrade 不得报错。
    command.downgrade(cfg, PREV_REV)
    _assert_downgraded(db_path)

    command.upgrade(cfg, NEW_REV)
    _assert_upgraded(db_path)


def test_migration_067_model_matches_schema():
    from app.models.agent_task import AgentTask

    table = AgentTask.__table__
    for name, column_type in NEW_COLUMNS.items():
        column = table.c[name]
        assert column.nullable is True, f"ORM 列 {name} 必须 nullable"
        rendered = str(column.type).upper()
        # SQLite/MySQL 方言渲染差异：只锁语义类型族，不锁 DDL 字符串。
        if name == "usage_by_model":
            assert "JSON" in rendered or "TEXT" in rendered
        else:
            assert rendered.startswith(column_type.split("(")[0])
    # 迁移创建的索引不登记在 ORM metadata（与 066 同款）；这里只锁索引列都在
    # ORM 表上存在，防止迁移/模型漂移。
    for expected_columns in EXPECTED_INDEXES.values():
        for column_name in expected_columns:
            assert column_name in table.c, f"索引列 {column_name} 不在 ORM 表上"

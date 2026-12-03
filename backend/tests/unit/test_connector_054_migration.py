"""迁移 054（连接器同步锁 / item retry_count）单头/幂等/往返测试。"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory

from alembic import command

BACKEND_ROOT = Path(__file__).resolve().parents[2]
PREV_REV = "053_sso_role_mapping"
NEW_REV = "054_connector_ops"
SOURCE_COLUMNS = {"sync_lock_token", "sync_lock_until", "last_sync_started_at"}
ITEM_COLUMNS = {"retry_count"}


def _cfg() -> Config:
    cfg = Config(str(BACKEND_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND_ROOT / "alembic"))
    return cfg


def _exec(db_path: Path, sql: str, params: tuple = ()) -> None:
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute(sql, params)
        conn.commit()


def _scalar(db_path: Path, sql: str, params: tuple = ()):
    with sqlite3.connect(str(db_path)) as conn:
        row = conn.execute(sql, params).fetchone()
    return row[0] if row else None


def _columns(db_path: Path, table: str) -> set[str]:
    with sqlite3.connect(str(db_path)) as conn:
        rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    return {row[1] for row in rows}


def _column_info(db_path: Path, table: str, column: str) -> tuple:
    with sqlite3.connect(str(db_path)) as conn:
        rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    for row in rows:
        if row[1] == column:
            return row
    raise AssertionError(f"column {column} missing from {table}")


def _seed_source(db_path: Path) -> None:
    _exec(
        db_path,
        "INSERT INTO users "
        "(id, username, email, hashed_password, role, is_active, is_superuser, created_at, updated_at) "
        "VALUES (1, 'u', 'u@example.com', 'h', 'user', 1, 0, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)",
    )
    _exec(
        db_path,
        "INSERT INTO organizations "
        "(id, name, color, is_private, level, sort_order, owner_id, created_at, updated_at) "
        "VALUES (1, 'o', '#18a058', 0, 1, 0, 1, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)",
    )
    _exec(
        db_path,
        "INSERT INTO knowledge_bases "
        "(id, organization_id, name, created_by, created_at) "
        "VALUES ('kb1', 1, 'kb', 1, CURRENT_TIMESTAMP)",
    )
    _exec(
        db_path,
        "INSERT INTO knowledge_sources "
        "(id, organization_id, knowledge_base_id, name, urls, interval_minutes, enabled, created_by) "
        "VALUES ('s1', 1, 'kb1', 'src', '[\"https://example.com/\"]', 60, 1, 1)",
    )
    _exec(
        db_path,
        "INSERT INTO knowledge_source_items "
        "(source_id, normalized_url, url_hash, status) "
        "VALUES ('s1', 'https://example.com/', "
        "'8f3c2b1a9d7e6f504d3c2b1a9d7e6f504d3c2b1a9d7e6f504d3c2b1a9d7e6f50', 'active')",
    )


def test_migration_054_single_head_and_round_trip(tmp_path, monkeypatch):
    from app.core.config import settings

    db_path = tmp_path / "mig_connector_054.db"
    monkeypatch.setattr(settings, "DATABASE_URL", f"sqlite+aiosqlite:///{db_path.as_posix()}")
    cfg = _cfg()

    script = ScriptDirectory.from_config(cfg)
    heads = script.get_heads()
    assert len(heads) == 1, f"迁移必须单头，实际 {heads}"
    chain = [rev.revision for rev in script.iterate_revisions(heads[0], "base")]
    assert NEW_REV in chain
    assert chain.index(PREV_REV) == chain.index(NEW_REV) + 1
    assert len(heads[0]) <= 32, "revision id 必须 <= 32（MySQL version_num VARCHAR(32)）"

    command.upgrade(cfg, PREV_REV)
    assert not (SOURCE_COLUMNS & _columns(db_path, "knowledge_sources"))
    assert not (ITEM_COLUMNS & _columns(db_path, "knowledge_source_items"))

    # 053 存量行：升级后立即满足 NOT NULL / 默认值，无需回填。
    _seed_source(db_path)
    base_source_columns = _columns(db_path, "knowledge_sources")
    base_item_columns = _columns(db_path, "knowledge_source_items")
    base_source_row = _scalar(
        db_path,
        "SELECT id || '|' || name || '|' || urls || '|' || interval_minutes FROM knowledge_sources",
    )
    base_item_row = _scalar(
        db_path,
        "SELECT source_id || '|' || normalized_url || '|' || status FROM knowledge_source_items",
    )

    command.upgrade(cfg, NEW_REV)
    assert _columns(db_path, "knowledge_sources") >= SOURCE_COLUMNS
    assert _columns(db_path, "knowledge_source_items") >= ITEM_COLUMNS
    assert _scalar(db_path, "SELECT retry_count FROM knowledge_source_items") == 0
    assert _scalar(db_path, "SELECT sync_lock_token FROM knowledge_sources") is None
    assert _scalar(db_path, "SELECT sync_lock_until FROM knowledge_sources") is None
    assert _scalar(db_path, "SELECT last_sync_started_at FROM knowledge_sources") is None
    # retry_count 是 NOT NULL（PRAGMA row: cid, name, type, notnull, default, pk）
    assert _column_info(db_path, "knowledge_source_items", "retry_count")[3] == 1

    command.downgrade(cfg, PREV_REV)
    # 只删本迁移追加的列：列集合必须精确回到 053（错删既有列会被这里点名）。
    assert _columns(db_path, "knowledge_sources") == base_source_columns
    assert _columns(db_path, "knowledge_source_items") == base_item_columns
    # 存量业务数据必须原样保留。
    assert (
        _scalar(
            db_path,
            "SELECT id || '|' || name || '|' || urls || '|' || interval_minutes FROM knowledge_sources",
        )
        == base_source_row
    )
    assert (
        _scalar(
            db_path,
            "SELECT source_id || '|' || normalized_url || '|' || status FROM knowledge_source_items",
        )
        == base_item_row
    )

    # 幂等：重复 upgrade/downgrade 不因半应用状态报错。
    command.upgrade(cfg, NEW_REV)
    command.upgrade(cfg, NEW_REV)
    assert _columns(db_path, "knowledge_sources") >= SOURCE_COLUMNS
    command.downgrade(cfg, PREV_REV)
    assert not (SOURCE_COLUMNS & _columns(db_path, "knowledge_sources"))


def test_migration_054_upgrade_skips_column_that_already_exists(tmp_path, monkeypatch):
    """半应用 DDL：某列已存在时 upgrade 仍应补齐其余列而不是报重复列。"""
    from app.core.config import settings

    db_path = tmp_path / "mig_054_half_upgrade.db"
    monkeypatch.setattr(settings, "DATABASE_URL", f"sqlite+aiosqlite:///{db_path.as_posix()}")
    cfg = _cfg()
    command.upgrade(cfg, PREV_REV)
    _exec(db_path, "ALTER TABLE knowledge_sources ADD COLUMN sync_lock_token VARCHAR(64)")
    # alembic_version 仍是 053；upgrade() 必须跳过已存在列、补齐其余三列。
    command.upgrade(cfg, NEW_REV)
    assert _columns(db_path, "knowledge_sources") >= SOURCE_COLUMNS
    assert _columns(db_path, "knowledge_source_items") >= ITEM_COLUMNS
    assert _scalar(db_path, "SELECT COUNT(*) FROM alembic_version") == 1


@pytest.mark.parametrize(
    ("table", "column"),
    [
        ("knowledge_sources", "sync_lock_token"),
        ("knowledge_sources", "sync_lock_until"),
        ("knowledge_sources", "last_sync_started_at"),
        ("knowledge_source_items", "retry_count"),
    ],
)
def test_migration_054_downgrade_skips_missing_columns(tmp_path, monkeypatch, table, column):
    """半应用状态：只 drop 存在的列，不因某列缺失而失败。"""
    from app.core.config import settings

    db_path = tmp_path / f"mig_054_{table}_{column}.db"
    monkeypatch.setattr(settings, "DATABASE_URL", f"sqlite+aiosqlite:///{db_path.as_posix()}")
    cfg = _cfg()
    command.upgrade(cfg, NEW_REV)
    _exec(db_path, f"ALTER TABLE {table} DROP COLUMN {column}")
    command.downgrade(cfg, PREV_REV)
    assert not (SOURCE_COLUMNS & _columns(db_path, "knowledge_sources"))
    assert not (ITEM_COLUMNS & _columns(db_path, "knowledge_source_items"))

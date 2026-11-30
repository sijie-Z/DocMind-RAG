"""迁移 056（连接器同步运行历史）单头/幂等/往返测试。"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory

from alembic import command

BACKEND_ROOT = Path(__file__).resolve().parents[2]
PREV_REV = "055_connector_sitemap"
NEW_REV = "056_connector_sync_runs"
RUNS = "knowledge_source_sync_runs"

EXPECTED_COLUMNS = {
    "id",
    "source_id",
    "organization_id",
    "trigger",
    "status",
    "started_at",
    "finished_at",
    "ok",
    "unchanged",
    "failed",
    "pruned",
    "error_code",
    "error_summary",
    "created_at",
}
EXPECTED_INDEXES = {
    "ix_knowledge_source_sync_runs_source_started",
    "ix_knowledge_source_sync_runs_org_started",
}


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


def _tables(db_path: Path) -> set[str]:
    with sqlite3.connect(str(db_path)) as conn:
        rows = conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    return {row[0] for row in rows}


def _columns(db_path: Path, table: str) -> list[tuple]:
    with sqlite3.connect(str(db_path)) as conn:
        return conn.execute(f"PRAGMA table_info({table})").fetchall()


def _indexes(db_path: Path, table: str) -> set[str]:
    with sqlite3.connect(str(db_path)) as conn:
        rows = conn.execute(f"PRAGMA index_list({table})").fetchall()
    return {row[1] for row in rows}


def _column_info(db_path: Path, table: str, column: str) -> tuple:
    for row in _columns(db_path, table):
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
        "(source_id, normalized_url, url_hash, status, retry_count) "
        "VALUES ('s1', 'https://example.com/', "
        "'8f3c2b1a9d7e6f504d3c2b1a9d7e6f504d3c2b1a9d7e6f504d3c2b1a9d7e6f50', 'active', 0)",
    )


def test_migration_056_single_head_and_round_trip(tmp_path, monkeypatch):
    from app.core.config import settings

    db_path = tmp_path / "mig_connector_056.db"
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
    assert RUNS not in _tables(db_path)

    # 055 存量业务数据：升级不应触碰。
    _seed_source(db_path)
    base_source_row = _scalar(
        db_path,
        "SELECT id || '|' || name || '|' || urls || '|' || interval_minutes FROM knowledge_sources",
    )
    base_item_row = _scalar(
        db_path,
        "SELECT source_id || '|' || normalized_url || '|' || status || '|' || retry_count "
        "FROM knowledge_source_items",
    )

    command.upgrade(cfg, NEW_REV)
    assert RUNS in _tables(db_path)
    assert {row[1] for row in _columns(db_path, RUNS)} == EXPECTED_COLUMNS
    assert _indexes(db_path, RUNS) >= EXPECTED_INDEXES

    # NOT NULL 与默认值（PRAGMA row: cid, name, type, notnull, default, pk）。
    trigger_info = _column_info(db_path, RUNS, "trigger")
    status_info = _column_info(db_path, RUNS, "status")
    assert trigger_info[3] == 1 and "scheduled" in str(trigger_info[4])
    assert status_info[3] == 1 and "running" in str(status_info[4])
    assert _column_info(db_path, RUNS, "started_at")[3] == 1
    assert _column_info(db_path, RUNS, "finished_at")[3] == 0
    assert _column_info(db_path, RUNS, "error_code")[3] == 0
    for counter in ("ok", "unchanged", "failed", "pruned"):
        info = _column_info(db_path, RUNS, counter)
        assert info[3] == 1 and str(info[4]) == "0", f"{counter} 必须 NOT NULL DEFAULT 0"

    # 只给必需列插入：默认值必须由 DB 补齐（闭集默认 + 计数 0）。
    _exec(
        db_path,
        "INSERT INTO knowledge_source_sync_runs (source_id, organization_id, started_at) "
        "VALUES ('s1', 1, CURRENT_TIMESTAMP)",
    )
    row = _scalar(
        db_path,
        "SELECT trigger || '|' || status || '|' || ok || '|' || unchanged || '|' || "
        "failed || '|' || pruned || '|' || (finished_at IS NULL) FROM knowledge_source_sync_runs",
    )
    assert row == "scheduled|running|0|0|0|0|1"
    # FK 真实生效（SQLite 需 PRAGMA foreign_keys=ON，_exec 已开启）。
    with pytest.raises(sqlite3.IntegrityError):
        _exec(
            db_path,
            "INSERT INTO knowledge_source_sync_runs (source_id, organization_id, started_at) "
            "VALUES ('missing-source', 1, CURRENT_TIMESTAMP)",
        )
    with pytest.raises(sqlite3.IntegrityError):
        _exec(
            db_path,
            "INSERT INTO knowledge_source_sync_runs (source_id, organization_id, started_at) "
            "VALUES ('s1', 999, CURRENT_TIMESTAMP)",
        )

    command.downgrade(cfg, PREV_REV)
    # 只删本表：其它表与存量业务数据原样保留。
    assert RUNS not in _tables(db_path)
    assert "knowledge_sources" in _tables(db_path)
    assert "knowledge_source_items" in _tables(db_path)
    assert (
        _scalar(
            db_path,
            "SELECT id || '|' || name || '|' || urls || '|' || interval_minutes "
            "FROM knowledge_sources",
        )
        == base_source_row
    )
    assert (
        _scalar(
            db_path,
            "SELECT source_id || '|' || normalized_url || '|' || status || '|' || retry_count "
            "FROM knowledge_source_items",
        )
        == base_item_row
    )

    # 幂等：重复 upgrade/downgrade 不因「表已存在/已不存在」报错。
    command.upgrade(cfg, NEW_REV)
    command.upgrade(cfg, NEW_REV)
    assert RUNS in _tables(db_path)
    assert _indexes(db_path, RUNS) >= EXPECTED_INDEXES
    command.downgrade(cfg, PREV_REV)
    command.downgrade(cfg, PREV_REV)
    assert RUNS not in _tables(db_path)


def test_migration_056_upgrade_skips_table_that_already_exists(tmp_path, monkeypatch):
    """半应用 DDL：表已存在时 upgrade 不得报「已存在」而失败。"""
    from app.core.config import settings

    db_path = tmp_path / "mig_056_half_upgrade.db"
    monkeypatch.setattr(settings, "DATABASE_URL", f"sqlite+aiosqlite:///{db_path.as_posix()}")
    cfg = _cfg()
    command.upgrade(cfg, PREV_REV)
    # 模拟半应用：表被手工建出（无索引），alembic 版本仍停在 055。
    _exec(
        db_path,
        f"CREATE TABLE {RUNS} ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "source_id VARCHAR(36) NOT NULL, "
        "organization_id INTEGER NOT NULL, "
        "started_at DATETIME NOT NULL)",
    )
    command.upgrade(cfg, NEW_REV)
    assert RUNS in _tables(db_path)
    assert _scalar(db_path, "SELECT COUNT(*) FROM alembic_version") == 1
    # 不重复建表（否则 create_table 会抛 OperationalError）。
    assert len([t for t in _tables(db_path) if t == RUNS]) == 1
    # 半应用表也补索引（索引列在该手工表里都存在）。
    assert _indexes(db_path, RUNS) >= EXPECTED_INDEXES


def test_migration_056_upgrade_recreates_missing_indexes(tmp_path, monkeypatch):
    """CREATE TABLE 与 CREATE INDEX 之间崩溃：upgrade 必须补齐两个索引。"""
    from app.core.config import settings

    db_path = tmp_path / "mig_056_missing_indexes.db"
    monkeypatch.setattr(settings, "DATABASE_URL", f"sqlite+aiosqlite:///{db_path.as_posix()}")
    cfg = _cfg()
    command.upgrade(cfg, NEW_REV)
    for index_name in EXPECTED_INDEXES:
        _exec(db_path, f"DROP INDEX {index_name}")
    # 版本退回 055，模拟「表已建、索引未建」的半应用状态。
    _exec(db_path, "UPDATE alembic_version SET version_num = ?", (PREV_REV,))
    assert not (EXPECTED_INDEXES & _indexes(db_path, RUNS))

    command.upgrade(cfg, NEW_REV)
    assert _indexes(db_path, RUNS) >= EXPECTED_INDEXES
    assert _scalar(db_path, "SELECT version_num FROM alembic_version") == NEW_REV


def test_migration_056_downgrade_skips_missing_table(tmp_path, monkeypatch):
    """半应用状态：表缺失时 downgrade 不得报错。"""
    from app.core.config import settings

    db_path = tmp_path / "mig_056_missing_table.db"
    monkeypatch.setattr(settings, "DATABASE_URL", f"sqlite+aiosqlite:///{db_path.as_posix()}")
    cfg = _cfg()
    command.upgrade(cfg, NEW_REV)
    _exec(db_path, f"DROP TABLE {RUNS}")
    command.downgrade(cfg, PREV_REV)
    assert RUNS not in _tables(db_path)
    assert _scalar(db_path, "SELECT version_num FROM alembic_version") == PREV_REV

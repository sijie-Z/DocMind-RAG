"""迁移 059（连接器同步失败告警两列）单头/幂等/往返测试。

覆盖：单 head 与链条位置、revision 长度 <=32；只新增
``knowledge_sources.alert_on_failure BOOLEAN NOT NULL DEFAULT 1`` 与
``last_alert_at DATETIME NULL``；存量行升级后开关为 1；insert 省略开关时由
DB 默认补齐；半应用（列已存在/已缺失）幂等；downgrade 只删本批两列且保留
其它列与存量数据。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory

from alembic import command

BACKEND_ROOT = Path(__file__).resolve().parents[2]
PREV_REV = "058_scim_groups"
NEW_REV = "059_connector_sync_alerts"
TABLE = "knowledge_sources"

PREV_COLUMNS = {
    "id",
    "organization_id",
    "knowledge_base_id",
    "name",
    "source_type",
    "sitemap_url",
    "urls",
    "interval_minutes",
    "enabled",
    "created_by",
    "next_sync_at",
    "last_synced_at",
    "last_status",
    "last_error",
    "sync_lock_token",
    "sync_lock_until",
    "last_sync_started_at",
    "created_at",
    "updated_at",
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


def _columns(db_path: Path, table: str) -> list[tuple]:
    with sqlite3.connect(str(db_path)) as conn:
        return conn.execute(f"PRAGMA table_info({table})").fetchall()


def _column_names(db_path: Path, table: str) -> set[str]:
    return {row[1] for row in _columns(db_path, table)}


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


def _base_source_row(db_path: Path):
    return _scalar(
        db_path,
        "SELECT id || '|' || name || '|' || urls || '|' || interval_minutes || '|' || "
        "enabled || '|' || source_type FROM knowledge_sources",
    )


def test_migration_059_single_head_and_round_trip(tmp_path, monkeypatch):
    from app.core.config import settings

    db_path = tmp_path / "mig_connector_059.db"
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
    assert _column_names(db_path, TABLE) == PREV_COLUMNS

    # 058 存量业务数据：升级不应触碰其它列/值。
    _seed_source(db_path)
    base_row = _base_source_row(db_path)

    command.upgrade(cfg, NEW_REV)
    columns = _column_names(db_path, TABLE)
    assert columns == PREV_COLUMNS | {"alert_on_failure", "last_alert_at"}

    # NOT NULL 与默认值（PRAGMA row: cid, name, type, notnull, default, pk）。
    alert_info = _column_info(db_path, TABLE, "alert_on_failure")
    assert alert_info[3] == 1, "alert_on_failure 必须 NOT NULL"
    assert str(alert_info[4]) == "1", "alert_on_failure 默认必须为 1（开）"
    assert _column_info(db_path, TABLE, "last_alert_at")[3] == 0

    # 存量行升级后开关为默认 1、冷却时间为 NULL。
    assert (
        _scalar(
            db_path,
            "SELECT alert_on_failure || '|' || (last_alert_at IS NULL) FROM knowledge_sources",
        )
        == "1|1"
    )
    assert _base_source_row(db_path) == base_row

    # 仅给既有必需列插入：开关默认值必须由 DB 补齐。
    _exec(
        db_path,
        "INSERT INTO knowledge_sources "
        "(id, organization_id, knowledge_base_id, name, urls, interval_minutes, enabled, created_by) "
        "VALUES ('s2', 1, 'kb1', 'src2', '[]', 60, 1, 1)",
    )
    assert _scalar(db_path, "SELECT alert_on_failure FROM knowledge_sources WHERE id = 's2'") == 1

    # 显式关闭开关并写入告警时间，downgrade 前值可持久化。
    _exec(
        db_path,
        "UPDATE knowledge_sources SET alert_on_failure = 0, last_alert_at = '2026-12-01 10:00:00'",
    )
    assert (
        _scalar(
            db_path,
            "SELECT alert_on_failure || '|' || last_alert_at FROM knowledge_sources WHERE id = 's1'",
        )
        == "0|2026-12-01 10:00:00"
    )

    # 版本退回 058 模拟半应用重跑：列已存在时 upgrade 必须跳过而不是报错。
    _exec(db_path, "UPDATE alembic_version SET version_num = ?", (PREV_REV,))
    command.upgrade(cfg, NEW_REV)
    assert _column_names(db_path, TABLE) == PREV_COLUMNS | {"alert_on_failure", "last_alert_at"}
    assert _scalar(db_path, "SELECT version_num FROM alembic_version") == NEW_REV

    command.downgrade(cfg, PREV_REV)
    # 只删本批两列：其它列与存量业务数据原样保留。
    assert _column_names(db_path, TABLE) == PREV_COLUMNS
    assert _scalar(db_path, "SELECT COUNT(*) FROM knowledge_sources") == 2
    assert _base_source_row(db_path) == base_row

    # 幂等：重复 downgrade / upgrade 不因「列已不存在/已存在」报错。
    command.downgrade(cfg, PREV_REV)
    assert _column_names(db_path, TABLE) == PREV_COLUMNS
    command.upgrade(cfg, NEW_REV)
    command.upgrade(cfg, NEW_REV)
    assert _column_names(db_path, TABLE) == PREV_COLUMNS | {"alert_on_failure", "last_alert_at"}


def test_migration_059_upgrade_skips_existing_column(tmp_path, monkeypatch):
    """半应用：alert_on_failure 已存在但版本仍停在 058，upgrade 只补缺失列。"""
    from app.core.config import settings

    db_path = tmp_path / "mig_059_half_upgrade.db"
    monkeypatch.setattr(settings, "DATABASE_URL", f"sqlite+aiosqlite:///{db_path.as_posix()}")
    cfg = _cfg()
    command.upgrade(cfg, PREV_REV)
    _exec(
        db_path,
        "ALTER TABLE knowledge_sources ADD COLUMN alert_on_failure BOOLEAN NOT NULL DEFAULT 1",
    )
    command.upgrade(cfg, NEW_REV)
    assert _column_names(db_path, TABLE) == PREV_COLUMNS | {"alert_on_failure", "last_alert_at"}


def test_migration_059_downgrade_skips_missing_column(tmp_path, monkeypatch):
    """半应用：last_alert_at 缺失时 downgrade 仍只删 alert_on_failure，不报错。"""
    from app.core.config import settings

    db_path = tmp_path / "mig_059_missing_column.db"
    monkeypatch.setattr(settings, "DATABASE_URL", f"sqlite+aiosqlite:///{db_path.as_posix()}")
    cfg = _cfg()
    command.upgrade(cfg, NEW_REV)
    _exec(db_path, "ALTER TABLE knowledge_sources DROP COLUMN last_alert_at")
    command.downgrade(cfg, PREV_REV)
    assert _column_names(db_path, TABLE) == PREV_COLUMNS
    assert _scalar(db_path, "SELECT version_num FROM alembic_version") == PREV_REV


@pytest.mark.parametrize("column", ["alert_on_failure", "last_alert_at"])
def test_migration_059_column_is_only_batch_scope(tmp_path, monkeypatch, column):
    """两列互不依赖：只删其一后，upgrade 补回缺失列且保留另一列。"""
    from app.core.config import settings

    db_path = tmp_path / f"mig_059_resume_{column}.db"
    monkeypatch.setattr(settings, "DATABASE_URL", f"sqlite+aiosqlite:///{db_path.as_posix()}")
    cfg = _cfg()
    command.upgrade(cfg, NEW_REV)
    _exec(db_path, f"ALTER TABLE knowledge_sources DROP COLUMN {column}")
    _exec(db_path, "UPDATE alembic_version SET version_num = ?", (PREV_REV,))
    command.upgrade(cfg, NEW_REV)
    assert _column_names(db_path, TABLE) == PREV_COLUMNS | {"alert_on_failure", "last_alert_at"}

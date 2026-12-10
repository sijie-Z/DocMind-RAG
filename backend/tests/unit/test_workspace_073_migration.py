"""迁移 073（对象登记表）单头/幂等/回填测试（批次五十八 M2）。

覆盖：单 head 与链条位置（072→073）、revision <=32；只新增
``workspace_objects`` 及列/唯一约束/索引；既有 manifest 对象 key 回填；
重复 upgrade/downgrade 幂等；downgrade 只删本迁移表。
"""

from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, inspect

from alembic import command

BACKEND_ROOT = Path(__file__).resolve().parents[2]
PREV_REV = "072_workspace_files"
NEW_REV = "073_workspace_objects"
OBJECTS = "workspace_objects"

COLUMNS = {
    "id",
    "object_key_hash",
    "object_name",
    "created_at",
    "last_touched_at",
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


def _tables(db_path: Path) -> set[str]:
    with sqlite3.connect(str(db_path)) as conn:
        return {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def _columns(db_path: Path, table: str) -> set[str]:
    with sqlite3.connect(str(db_path)) as conn:
        return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


def _index_names(db_path: Path, table: str) -> set[str]:
    with sqlite3.connect(str(db_path)) as conn:
        return {row[1] for row in conn.execute(f"PRAGMA index_list({table})")}


def _unique_names(db_path: Path, table: str) -> set[str]:
    engine = create_engine(f"sqlite:///{db_path.as_posix()}")
    try:
        constraints = {
            item["name"]
            for item in inspect(engine).get_unique_constraints(table)
            if item.get("name")
        }
        unique_indexes = {
            item["name"]
            for item in inspect(engine).get_indexes(table)
            if item.get("unique") and item.get("name")
        }
        return constraints | unique_indexes
    finally:
        engine.dispose()


def _seed(db_path: Path) -> None:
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
        "INSERT INTO workspace_files "
        "(id, organization_id, user_id, session_id, path, size, sha256, mime_type, "
        "storage_object_name, status) "
        "VALUES ('f1', 1, 1, 's1', 'a.txt', 3, 'h', 'text/plain', "
        "'workspaces/1/s1/a.txt/abcdef0123456789', 'active')",
    )


def test_migration_073_single_head_roundtrip_and_backfill(tmp_path, monkeypatch):
    from app.core.config import settings

    db_path = tmp_path / "mig_workspace_073.db"
    monkeypatch.setattr(settings, "DATABASE_URL", f"sqlite+aiosqlite:///{db_path.as_posix()}")
    cfg = _cfg()

    script = ScriptDirectory.from_config(cfg)
    heads = script.get_heads()
    assert len(heads) == 1, f"迁移必须单头，实际 {heads}"
    chain = [rev.revision for rev in script.iterate_revisions(heads[0], "base")]
    assert NEW_REV in chain
    assert chain.index(PREV_REV) == chain.index(NEW_REV) + 1
    assert len(heads[0]) <= 32

    command.upgrade(cfg, PREV_REV)
    assert OBJECTS not in _tables(db_path)
    _seed(db_path)
    command.upgrade(cfg, NEW_REV)

    assert OBJECTS in _tables(db_path)
    assert _columns(db_path, OBJECTS) == COLUMNS
    assert "ix_workspace_objects_created" in _index_names(db_path, OBJECTS)
    assert "uq_workspace_objects_key_hash" in _unique_names(db_path, OBJECTS)
    # 回填：既有 manifest 对象 key 生成 hash 登记。
    expected_hash = hashlib.sha256(b"workspaces/1/s1/a.txt/abcdef0123456789").hexdigest()
    assert (
        _scalar(
            db_path,
            f"SELECT object_key_hash FROM {OBJECTS} WHERE object_name=?",
            ("workspaces/1/s1/a.txt/abcdef0123456789",),
        )
        == expected_hash
    )
    # 唯一 hash。
    try:
        _exec(
            db_path,
            f"INSERT INTO {OBJECTS} (object_key_hash, object_name) VALUES (?, 'dup')",
            (expected_hash,),
        )
        raise AssertionError("重复 object_key_hash 必须被唯一约束拒绝")
    except sqlite3.IntegrityError:
        pass

    command.downgrade(cfg, PREV_REV)
    assert OBJECTS not in _tables(db_path)
    assert _scalar(db_path, "SELECT COUNT(*) FROM workspace_files") == 1
    command.downgrade(cfg, PREV_REV)
    command.upgrade(cfg, NEW_REV)
    command.upgrade(cfg, NEW_REV)
    assert _columns(db_path, OBJECTS) == COLUMNS


def test_migration_073_backfills_indexes_when_table_exists(tmp_path, monkeypatch):
    """M1/M2 迁移守卫：表已存在但索引缺失（崩溃重放）必须补建命名索引。"""
    from app.core.config import settings

    db_path = tmp_path / "mig_workspace_073_partial.db"
    monkeypatch.setattr(settings, "DATABASE_URL", f"sqlite+aiosqlite:///{db_path.as_posix()}")
    cfg = _cfg()
    command.upgrade(cfg, PREV_REV)
    _seed(db_path)
    # 模拟 CREATE TABLE 后进程崩溃：列齐全、无唯一约束/索引。
    _exec(
        db_path,
        f"""CREATE TABLE {OBJECTS} (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            object_key_hash VARCHAR(64) NOT NULL,
            object_name VARCHAR(1024) NOT NULL,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            last_touched_at DATETIME,
            updated_at DATETIME
        )""",
    )
    assert "ix_workspace_objects_created" not in _index_names(db_path, OBJECTS)
    assert "uq_workspace_objects_key_hash" not in _unique_names(db_path, OBJECTS)

    command.upgrade(cfg, NEW_REV)
    assert "ix_workspace_objects_created" in _index_names(db_path, OBJECTS)
    assert "uq_workspace_objects_key_hash" in _unique_names(db_path, OBJECTS)
    assert (
        _scalar(
            db_path,
            f"SELECT COUNT(*) FROM {OBJECTS} WHERE object_name=?",
            ("workspaces/1/s1/a.txt/abcdef0123456789",),
        )
        == 1
    )


def test_workspace_object_model_matches_migration():
    import app.models  # noqa: F401
    from app.core.database import Base

    assert OBJECTS in Base.metadata.tables
    assert set(Base.metadata.tables[OBJECTS].columns.keys()) == COLUMNS

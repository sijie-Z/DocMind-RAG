"""迁移 072（会话工作区 manifest + 用量）单头/幂等/往返测试（批次五十八）。

覆盖：单 head 与链条位置（071→072）、revision 长度 <=32；只创建两张工作区
表及列/唯一约束/索引；存量组织/用户升级不受影响；外键语义（组织删除级联、
用户删除级联/SET NULL）；重复 upgrade/downgrade 幂等；downgrade 只删本迁移表。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory

from alembic import command

BACKEND_ROOT = Path(__file__).resolve().parents[2]
PREV_REV = "071_im_gateway"
NEW_REV = "072_workspace_files"
FILES = "workspace_files"
USAGE = "workspace_usage"

FILE_COLUMNS = {
    "id",
    "organization_id",
    "user_id",
    "session_id",
    "path",
    "size",
    "sha256",
    "mime_type",
    "storage_object_name",
    "status",
    "created_by",
    "created_at",
    "updated_at",
    "expires_at",
    "deleted_at",
}
USAGE_COLUMNS = {
    "id",
    "organization_id",
    "session_id",
    "total_bytes",
    "total_files",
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


def _foreign_keys(db_path: Path, table: str) -> list[tuple]:
    with sqlite3.connect(str(db_path)) as conn:
        return conn.execute(f"PRAGMA foreign_key_list({table})").fetchall()


def _indexes(db_path: Path, table: str) -> set[str]:
    with sqlite3.connect(str(db_path)) as conn:
        return {row[1] for row in conn.execute(f"PRAGMA index_list({table})").fetchall()}


def _tables(db_path: Path) -> set[str]:
    with sqlite3.connect(str(db_path)) as conn:
        return {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def _seed_org_user(db_path: Path) -> None:
    _exec(
        db_path,
        "INSERT INTO users "
        "(id, username, email, hashed_password, role, is_active, is_superuser, created_at, updated_at) "
        "VALUES (1, 'u', 'u@example.com', 'h', 'user', 1, 0, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)",
    )
    # 非组织 owner 的成员：用于验证用户删除级联（组织 owner 有外键保护）。
    _exec(
        db_path,
        "INSERT INTO users "
        "(id, username, email, hashed_password, role, is_active, is_superuser, created_at, updated_at) "
        "VALUES (5, 'm', 'm@example.com', 'h', 'user', 1, 0, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)",
    )
    _exec(
        db_path,
        "INSERT INTO organizations "
        "(id, name, color, is_private, level, sort_order, owner_id, created_at, updated_at) "
        "VALUES (1, 'o', '#18a058', 0, 1, 0, 1, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)",
    )


def test_migration_072_single_head_and_round_trip(tmp_path, monkeypatch):
    from app.core.config import settings

    db_path = tmp_path / "mig_workspace_072.db"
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
    assert FILES not in _tables(db_path)
    assert USAGE not in _tables(db_path)

    _seed_org_user(db_path)
    command.upgrade(cfg, NEW_REV)

    tables = _tables(db_path)
    assert {FILES, USAGE} <= tables
    assert _column_names(db_path, FILES) == FILE_COLUMNS
    assert _column_names(db_path, USAGE) == USAGE_COLUMNS

    # 可空性/默认值：status/usage 计数有服务端默认；size 由模型写侧默认（无 server default）；TTL/删除时间可空。
    assert _column_info(db_path, FILES, "status")[4] in ("active", "'active'")
    assert _column_info(db_path, FILES, "size")[4] is None
    assert _column_info(db_path, FILES, "expires_at")[3] == 0
    assert _column_info(db_path, FILES, "deleted_at")[3] == 0
    assert _column_info(db_path, USAGE, "session_id")[4] in ("", "''")
    assert _column_info(db_path, USAGE, "total_bytes")[4] in ("0", "'0'")
    assert _column_info(db_path, USAGE, "total_files")[4] in ("0", "'0'")

    # 外键语义：组织删除级联；用户删除级联（manifest 属于用户）；created_by SET NULL。
    file_fks = {}
    for row in _foreign_keys(db_path, FILES):
        file_fks.setdefault(row[2], []).append(row[6])
    assert "CASCADE" in file_fks["organizations"]
    assert "CASCADE" in file_fks["users"]
    assert "SET NULL" in file_fks["users"]
    usage_fks = {row[2]: row[6] for row in _foreign_keys(db_path, USAGE)}
    assert usage_fks["organizations"] == "CASCADE"

    # 唯一约束（SQLite autoindex origin='u'）与列表/reaper 索引。
    file_index_rows = list(
        sqlite3.connect(str(db_path)).execute(f"PRAGMA index_list({FILES})").fetchall()
    )
    assert any(row[2] == 1 and row[3] == "u" for row in file_index_rows)
    assert "ix_workspace_files_org_session" in _indexes(db_path, FILES)
    assert "ix_workspace_files_session_status" in _indexes(db_path, FILES)
    assert "ix_workspace_files_status_expires" in _indexes(db_path, FILES)
    usage_index_rows = list(
        sqlite3.connect(str(db_path)).execute(f"PRAGMA index_list({USAGE})").fetchall()
    )
    assert any(row[2] == 1 and row[3] == "u" for row in usage_index_rows)

    _exec(
        db_path,
        f"INSERT INTO {FILES} "
        "(id, organization_id, user_id, session_id, path, size, sha256, mime_type, "
        "storage_object_name, status) "
        "VALUES ('f1', 1, 5, 's1', 'a.txt', 3, 'h', 'text/plain', 'workspaces/1/s1/a.txt/h', 'active')",
    )
    # 同作用域同路径唯一（文件身份）。
    try:
        _exec(
            db_path,
            f"INSERT INTO {FILES} "
            "(id, organization_id, user_id, session_id, path, size, sha256, mime_type, "
            "storage_object_name, status) "
            "VALUES ('f2', 1, 5, 's1', 'a.txt', 4, 'h2', 'text/plain', 'workspaces/1/s1/a.txt/h2', 'active')",
        )
        raise AssertionError("同 (org,user,session,path) 必须被唯一约束拒绝")
    except sqlite3.IntegrityError:
        pass
    _exec(
        db_path,
        f"INSERT INTO {USAGE} (organization_id, session_id, total_bytes, total_files) "
        "VALUES (1, '', 3, 1)",
    )
    try:
        _exec(
            db_path,
            f"INSERT INTO {USAGE} (organization_id, session_id, total_bytes, total_files) "
            "VALUES (1, '', 9, 9)",
        )
        raise AssertionError("同 (org, session) 用量行必须唯一")
    except sqlite3.IntegrityError:
        pass

    # 用户删除 → manifest 级联；组织删除 → 用量级联。
    _exec(db_path, "DELETE FROM users WHERE id = 5")
    assert _scalar(db_path, f"SELECT COUNT(*) FROM {FILES}") == 0
    _exec(db_path, "DELETE FROM organizations WHERE id = 1")
    assert _scalar(db_path, f"SELECT COUNT(*) FROM {USAGE}") == 0

    command.downgrade(cfg, PREV_REV)
    tables = _tables(db_path)
    assert not ({FILES, USAGE} & tables)

    # 幂等：重复 downgrade / upgrade 不报错。
    command.downgrade(cfg, PREV_REV)
    command.upgrade(cfg, NEW_REV)
    command.upgrade(cfg, NEW_REV)
    assert _column_names(db_path, FILES) == FILE_COLUMNS


def test_workspace_models_define_expected_tables():
    """模型层与迁移列集合一致（防漂移）。"""
    import app.models  # noqa: F401
    from app.core.database import Base

    assert {FILES, USAGE} <= set(Base.metadata.tables)
    assert set(Base.metadata.tables[FILES].columns.keys()) == FILE_COLUMNS
    assert set(Base.metadata.tables[USAGE].columns.keys()) == USAGE_COLUMNS

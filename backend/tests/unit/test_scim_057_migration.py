"""迁移 057（SCIM 2.0 用户供应）单头/幂等/约束/往返测试。"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory

from alembic import command

BACKEND_ROOT = Path(__file__).resolve().parents[2]
PREV_REV = "056_connector_sync_runs"
NEW_REV = "057_scim_provisioning"
TOKENS = "organization_scim_tokens"
LINKS = "user_scim_links"
TOKEN_INDEX = "ix_organization_scim_tokens_org_revoked"
LINK_INDEX = "ix_user_scim_links_org_external"


def _cfg() -> Config:
    cfg = Config(str(BACKEND_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND_ROOT / "alembic"))
    return cfg


def _connect(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def _exec(db_path: Path, sql: str, params: tuple = ()) -> None:
    with _connect(db_path) as conn:
        conn.execute(sql, params)
        conn.commit()


def _scalar(db_path: Path, sql: str, params: tuple = ()):
    with _connect(db_path) as conn:
        row = conn.execute(sql, params).fetchone()
    return row[0] if row else None


def _columns(db_path: Path, table: str) -> set[str]:
    with _connect(db_path) as conn:
        rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    return {row[1] for row in rows}


def _column_info(db_path: Path, table: str, column: str) -> tuple:
    with _connect(db_path) as conn:
        rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    for row in rows:
        if row[1] == column:
            return row
    raise AssertionError(f"column {column} missing from {table}")


def _index_names(db_path: Path, table: str) -> set[str]:
    with _connect(db_path) as conn:
        rows = conn.execute(f"PRAGMA index_list({table})").fetchall()
    return {row[1] for row in rows}


def _table_names(db_path: Path) -> set[str]:
    with _connect(db_path) as conn:
        rows = conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    return {row[0] for row in rows}


def _seed(db_path: Path) -> None:
    _exec(
        db_path,
        "INSERT INTO users "
        "(id, username, email, hashed_password, role, is_active, is_superuser, created_at, updated_at) "
        "VALUES (1, 'owner', 'owner@example.com', 'h', 'user', 1, 0, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)",
    )
    _exec(
        db_path,
        "INSERT INTO users "
        "(id, username, email, hashed_password, role, is_active, is_superuser, created_at, updated_at) "
        "VALUES (2, 'member', 'member@example.com', 'h', 'user', 1, 0, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)",
    )
    _exec(
        db_path,
        "INSERT INTO users "
        "(id, username, email, hashed_password, role, is_active, is_superuser, created_at, updated_at) "
        "VALUES (3, 'third', 'third@example.com', 'h', 'user', 1, 0, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)",
    )
    for org_id, name in ((1, "org-a"), (2, "org-b"), (3, "org-c")):
        _exec(
            db_path,
            "INSERT INTO organizations "
            "(id, name, color, is_private, level, sort_order, owner_id, created_at, updated_at) "
            "VALUES (?, ?, '#18a058', 0, 1, 0, 1, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)",
            (org_id, name),
        )


def _insert_token(db_path: Path, token_hash: str, org_id: int = 1, creator: int = 1) -> None:
    _exec(
        db_path,
        f"INSERT INTO {TOKENS} "
        "(organization_id, name, token_hash, token_prefix, created_by) "
        "VALUES (?, 'idp', ?, 'dm_scim_abcd', ?)",
        (org_id, token_hash, creator),
    )


def _insert_link(db_path: Path, org_id: int, user_id: int, external_id: str | None) -> None:
    _exec(
        db_path,
        f"INSERT INTO {LINKS} (organization_id, user_id, external_id) VALUES (?, ?, ?)",
        (org_id, user_id, external_id),
    )


def test_migration_057_single_head_and_round_trip(tmp_path, monkeypatch):
    from app.core.config import settings

    db_path = tmp_path / "mig_scim_057.db"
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
    assert {TOKENS, LINKS} & _table_names(db_path) == set()
    assert "scim_managed" not in _columns(db_path, "users")
    _seed(db_path)
    baseline_user_columns = _columns(db_path, "users")
    baseline_org_columns = _columns(db_path, "organizations")
    baseline_user_row = _scalar(
        db_path, "SELECT id || '|' || username || '|' || email FROM users WHERE id = 1"
    )

    command.upgrade(cfg, NEW_REV)
    assert {TOKENS, LINKS} <= _table_names(db_path)
    assert _columns(db_path, TOKENS) == {
        "id",
        "organization_id",
        "name",
        "token_hash",
        "token_prefix",
        "created_by",
        "created_at",
        "last_used_at",
        "revoked_at",
    }
    assert _columns(db_path, LINKS) == {"id", "organization_id", "user_id", "external_id"}

    # users.scim_managed：NOT NULL、默认 0、存量行回填 0。
    info = _column_info(db_path, "users", "scim_managed")
    assert info[3] == 1, "scim_managed 必须 NOT NULL"
    assert "0" in str(info[4]), "scim_managed 默认必须为 0"
    assert _scalar(db_path, "SELECT scim_managed FROM users WHERE id = 1") == 0
    assert _scalar(db_path, "SELECT COUNT(*) FROM users WHERE scim_managed IS NULL") == 0

    # 索引齐备（含 CREATE TABLE 与 CREATE INDEX 之间崩溃后的补齐目标）。
    assert TOKEN_INDEX in _index_names(db_path, TOKENS)
    assert LINK_INDEX in _index_names(db_path, LINKS)

    # 唯一约束：token_hash 全局唯一；link 的 (org,user) 与 (org,externalId) 唯一；
    # 同一组织多个 NULL external_id 合法，跨组织同名 external_id 合法。
    _insert_token(db_path, "a" * 64)
    with pytest.raises(sqlite3.IntegrityError):
        _insert_token(db_path, "a" * 64)
    _insert_token(db_path, "b" * 64, org_id=2, creator=2)

    _insert_link(db_path, 1, 1, "ext-1")
    _insert_link(db_path, 1, 2, None)
    _insert_link(db_path, 1, 3, None)  # 多个 NULL external_id 在 MySQL/SQLite 均合法
    with pytest.raises(sqlite3.IntegrityError):
        _insert_link(db_path, 1, 1, "ext-2")
    with pytest.raises(sqlite3.IntegrityError):
        _insert_link(db_path, 1, 2, "ext-1")
    with pytest.raises(sqlite3.IntegrityError):
        _insert_link(db_path, 1, 3, None)  # (org,user) 重复
    _insert_link(db_path, 2, 2, "ext-1")  # 跨组织 external_id 合法

    # 级联：删除组织清令牌与链接；删除用户清链接。
    _exec(db_path, "DELETE FROM organizations WHERE id = 2")
    assert _scalar(db_path, f"SELECT COUNT(*) FROM {TOKENS} WHERE organization_id = 2") == 0
    assert _scalar(db_path, f"SELECT COUNT(*) FROM {LINKS} WHERE organization_id = 2") == 0
    _exec(db_path, "DELETE FROM users WHERE id = 2")
    assert _scalar(db_path, f"SELECT COUNT(*) FROM {LINKS} WHERE user_id = 2") == 0

    command.downgrade(cfg, PREV_REV)
    # 只删本批对象：两表消失、users 列集合精确回到 056，存量业务数据原样保留。
    assert {TOKENS, LINKS} & _table_names(db_path) == set()
    assert _columns(db_path, "users") == baseline_user_columns
    assert _columns(db_path, "organizations") == baseline_org_columns
    assert (
        _scalar(db_path, "SELECT id || '|' || username || '|' || email FROM users WHERE id = 1")
        == baseline_user_row
    )
    # 056 的表不得被本迁移 downgrade 连带删除。
    assert "knowledge_source_sync_runs" in _table_names(db_path)

    # 幂等：重复 upgrade/downgrade 不因半应用/重复执行报错。
    command.upgrade(cfg, NEW_REV)
    command.upgrade(cfg, NEW_REV)
    assert {TOKENS, LINKS} <= _table_names(db_path)
    command.downgrade(cfg, PREV_REV)
    assert {TOKENS, LINKS} & _table_names(db_path) == set()
    assert _scalar(db_path, "SELECT COUNT(*) FROM alembic_version") == 1


def test_migration_057_half_application_is_repaired(tmp_path, monkeypatch):
    """半应用：users 列已手工追加、link 表已存在时，upgrade 只补缺不报错。"""
    from app.core.config import settings

    db_path = tmp_path / "mig_057_half.db"
    monkeypatch.setattr(settings, "DATABASE_URL", f"sqlite+aiosqlite:///{db_path.as_posix()}")
    cfg = _cfg()
    command.upgrade(cfg, PREV_REV)
    _seed(db_path)
    # 模拟崩溃留下的半应用对象：列存在但可空，link 表已建但缺索引。
    _exec(db_path, "ALTER TABLE users ADD COLUMN scim_managed BOOLEAN")
    _exec(
        db_path,
        f"CREATE TABLE {LINKS} ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "organization_id INTEGER NOT NULL, "
        "user_id INTEGER NOT NULL, "
        "external_id VARCHAR(255), "
        "UNIQUE (organization_id, user_id), "
        "UNIQUE (organization_id, external_id))",
    )
    command.upgrade(cfg, NEW_REV)
    assert TOKENS in _table_names(db_path)
    assert "scim_managed" in _columns(db_path, "users")
    assert _scalar(db_path, "SELECT scim_managed FROM users WHERE id = 1") == 0
    assert LINK_INDEX in _index_names(db_path, LINKS), "半应用表必须补齐缺失索引"
    assert _scalar(db_path, "SELECT COUNT(*) FROM alembic_version") == 1


def test_migration_057_downgrade_skips_missing_tables(tmp_path, monkeypatch):
    """downgrade 只在对象存在时删除，不因某个表缺失而失败。"""
    from app.core.config import settings

    db_path = tmp_path / "mig_057_missing.db"
    monkeypatch.setattr(settings, "DATABASE_URL", f"sqlite+aiosqlite:///{db_path.as_posix()}")
    cfg = _cfg()
    command.upgrade(cfg, NEW_REV)
    _exec(db_path, f"DROP TABLE {TOKENS}")
    command.downgrade(cfg, PREV_REV)
    assert LINKS not in _table_names(db_path)
    assert "scim_managed" not in _columns(db_path, "users")


def test_orm_metadata_matches_migration_shape():
    """模型层与迁移同形：两表 + scim_managed 默认 False。"""
    import app.models  # noqa: F401
    from app.core.database import Base
    from app.models.user import User

    assert TOKENS in Base.metadata.tables
    assert LINKS in Base.metadata.tables
    assert set(Base.metadata.tables[TOKENS].columns.keys()) == {
        "id",
        "organization_id",
        "name",
        "token_hash",
        "token_prefix",
        "created_by",
        "created_at",
        "last_used_at",
        "revoked_at",
    }
    assert set(Base.metadata.tables[LINKS].columns.keys()) == {
        "id",
        "organization_id",
        "user_id",
        "external_id",
    }
    column = User.__table__.c.scim_managed
    assert column.nullable is False
    assert column.default is not None and column.default.arg is False
    assert str(column.server_default.arg) == "0"


def test_scim_enabled_defaults_off():
    from app.core.config import settings

    assert settings.SCIM_ENABLED is False

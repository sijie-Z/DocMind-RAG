"""迁移 053（SSO 角色映射 / RP-initiated logout 配置）单头/幂等/往返测试。"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory

from alembic import command

BACKEND_ROOT = Path(__file__).resolve().parents[2]
PREV_REV = "052_knowledge_sources"
NEW_REV = "053_sso_role_mapping"
TABLE = "organization_sso_configs"
NEW_COLUMNS = {"role_claim", "group_role_mapping", "logout_enabled"}


def _cfg() -> Config:
    cfg = Config(str(BACKEND_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND_ROOT / "alembic"))
    return cfg


def _exec(db_path: Path, sql: str, params: tuple = ()) -> None:
    with sqlite3.connect(str(db_path)) as conn:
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
    raise AssertionError(f"column {column} missing")


def test_migration_053_single_head_and_round_trip(tmp_path, monkeypatch):
    from app.core.config import settings

    db_path = tmp_path / "mig_sso_053.db"
    monkeypatch.setattr(settings, "DATABASE_URL", f"sqlite+aiosqlite:///{db_path.as_posix()}")
    cfg = _cfg()

    script = ScriptDirectory.from_config(cfg)
    heads = script.get_heads()
    assert len(heads) == 1, f"迁移必须单头，实际 {heads}"
    chain = [rev.revision for rev in script.iterate_revisions(heads[0], "base")]
    assert NEW_REV in chain
    assert chain.index(PREV_REV) == chain.index(NEW_REV) + 1
    assert len(NEW_REV) <= 32, "revision id 必须 <= 32（MySQL version_num VARCHAR(32)）"

    command.upgrade(cfg, PREV_REV)
    assert not (NEW_COLUMNS & _columns(db_path, TABLE))

    # 052 存量配置：升级后必须立刻可读且带默认值。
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
        "INSERT INTO organization_sso_configs "
        "(id, organization_id, issuer, client_id, secret_ciphertext, enabled) "
        "VALUES (1, 1, 'https://idp.example.com', 'c', 'cipher', 1)",
    )

    command.upgrade(cfg, NEW_REV)
    columns = _columns(db_path, TABLE)
    assert columns >= NEW_COLUMNS
    assert (
        _scalar(db_path, "SELECT role_claim FROM organization_sso_configs WHERE id=1") == "groups"
    )
    assert _scalar(db_path, "SELECT logout_enabled FROM organization_sso_configs WHERE id=1") == 0
    assert (
        _scalar(db_path, "SELECT group_role_mapping FROM organization_sso_configs WHERE id=1")
        is None
    )
    role_info = _column_info(db_path, TABLE, "role_claim")
    assert role_info[3] == 1  # NOT NULL
    logout_info = _column_info(db_path, TABLE, "logout_enabled")
    assert logout_info[3] == 1  # NOT NULL

    # 单列半应用状态：只补缺失列，不重复 ADD COLUMN。
    _exec(db_path, f"ALTER TABLE {TABLE} DROP COLUMN logout_enabled")
    assert "logout_enabled" not in _columns(db_path, TABLE)
    command.stamp(cfg, PREV_REV)
    command.upgrade(cfg, NEW_REV)
    assert _columns(db_path, TABLE) >= NEW_COLUMNS
    assert _scalar(db_path, "SELECT COUNT(*) FROM organization_sso_configs") == 1

    # downgrade 只删本迁移三列，配置行与 051 既有列保持不变。
    command.downgrade(cfg, PREV_REV)
    columns = _columns(db_path, TABLE)
    assert not (NEW_COLUMNS & columns)
    assert {"issuer", "client_id", "secret_ciphertext", "enabled"} <= columns
    assert _scalar(db_path, "SELECT COUNT(*) FROM organization_sso_configs") == 1
    assert (
        _scalar(db_path, "SELECT issuer FROM organization_sso_configs WHERE id=1")
        == "https://idp.example.com"
    )

    # 幂等：重复 upgrade / downgrade 不因半应用状态报错。
    command.upgrade(cfg, NEW_REV)
    command.upgrade(cfg, NEW_REV)
    assert _columns(db_path, TABLE) >= NEW_COLUMNS
    command.downgrade(cfg, PREV_REV)
    command.downgrade(cfg, PREV_REV)
    assert not (NEW_COLUMNS & _columns(db_path, TABLE))
    assert _scalar(db_path, "SELECT COUNT(*) FROM organization_sso_configs") == 1


def test_migration_053_downgrade_skips_missing_columns(tmp_path, monkeypatch):
    """半应用状态：缺一列时 downgrade 仍只删存在的列，不因另一列缺失失败。"""
    from app.core.config import settings

    db_path = tmp_path / "mig_sso_053_half.db"
    monkeypatch.setattr(settings, "DATABASE_URL", f"sqlite+aiosqlite:///{db_path.as_posix()}")
    cfg = _cfg()

    command.upgrade(cfg, NEW_REV)
    _exec(db_path, f"ALTER TABLE {TABLE} DROP COLUMN group_role_mapping")
    command.stamp(cfg, NEW_REV)
    command.downgrade(cfg, PREV_REV)
    assert not (NEW_COLUMNS & _columns(db_path, TABLE))

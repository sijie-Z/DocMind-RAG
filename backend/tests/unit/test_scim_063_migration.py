"""迁移 063（组织级 SCIM 设置表）单头/幂等/往返测试。

覆盖：单 head 与链条位置、revision 长度 <=32；只创建
``organization_scim_settings`` 一张表（organization_id PK + 两外键 + 更新时间列）；
存量组织/用户升级后不受影响；外键语义（组织删除级联、用户删除 SET NULL）；
半应用（表已存在/已缺失）幂等；downgrade 只删本表且保留其它表与数据。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory

from alembic import command

BACKEND_ROOT = Path(__file__).resolve().parents[2]
PREV_REV = "062_connector_s3"
NEW_REV = "063_scim_settings"
TABLE = "organization_scim_settings"
NEW_COLUMNS = {"organization_id", "group_role_mapping", "updated_by", "updated_at"}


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
    _exec(
        db_path,
        "INSERT INTO users "
        "(id, username, email, hashed_password, role, is_active, is_superuser, created_at, updated_at) "
        "VALUES (2, 'u2', 'u2@example.com', 'h', 'user', 1, 0, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)",
    )
    _exec(
        db_path,
        "INSERT INTO users "
        "(id, username, email, hashed_password, role, is_active, is_superuser, created_at, updated_at) "
        "VALUES (3, 'u3', 'u3@example.com', 'h', 'user', 1, 0, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)",
    )
    _exec(
        db_path,
        "INSERT INTO organizations "
        "(id, name, color, is_private, level, sort_order, owner_id, created_at, updated_at) "
        "VALUES (2, 'o2', '#18a058', 0, 1, 0, 2, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)",
    )
    _exec(
        db_path,
        "INSERT INTO organizations "
        "(id, name, color, is_private, level, sort_order, owner_id, created_at, updated_at) "
        "VALUES (1, 'o', '#18a058', 0, 1, 0, 1, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)",
    )


def test_migration_063_single_head_and_round_trip(tmp_path, monkeypatch):
    from app.core.config import settings

    db_path = tmp_path / "mig_scim_063.db"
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
    assert TABLE not in _tables(db_path)

    # 062 存量组织/用户：升级不应触碰。
    _seed_org_user(db_path)

    command.upgrade(cfg, NEW_REV)
    assert TABLE in _tables(db_path)
    assert _column_names(db_path, TABLE) == NEW_COLUMNS

    # organization_id 是主键；updated_by 可空；updated_at 非空。
    org_info = _column_info(db_path, TABLE, "organization_id")
    assert org_info[3] == 1, "organization_id 必须 NOT NULL（主键）"
    assert org_info[5] == 1, "organization_id 必须是主键"
    assert _column_info(db_path, TABLE, "group_role_mapping")[3] == 0
    assert _column_info(db_path, TABLE, "updated_by")[3] == 0
    assert _column_info(db_path, TABLE, "updated_at")[3] == 1

    # 外键语义：组织删除 CASCADE；用户删除 SET NULL。
    fks = {row[2]: row for row in _foreign_keys(db_path, TABLE)}
    assert fks["organizations"][6] == "CASCADE"
    assert fks["users"][6] == "SET NULL"

    # 每组织一行；写入映射与更新者。
    _exec(
        db_path,
        "INSERT INTO organization_scim_settings "
        "(organization_id, group_role_mapping, updated_by) VALUES (1, ?, 3)",
        ('{"Admins":"org_admin"}',),
    )
    assert (
        _scalar(
            db_path,
            "SELECT organization_id || '|' || group_role_mapping || '|' || updated_by "
            "FROM organization_scim_settings",
        )
        == '1|{"Admins":"org_admin"}|3'
    )

    # 删除用户 → updated_by 置 NULL（不删行）。
    _exec(db_path, "DELETE FROM users WHERE id = 3")
    assert _scalar(db_path, "SELECT updated_by FROM organization_scim_settings") is None
    assert _scalar(db_path, "SELECT COUNT(*) FROM organization_scim_settings") == 1

    # 删除组织 → 设置行级联清理。
    _exec(db_path, "DELETE FROM organizations WHERE id = 1")
    assert _scalar(db_path, "SELECT COUNT(*) FROM organization_scim_settings") == 0

    command.downgrade(cfg, PREV_REV)
    # 只删本表：其它表与存量数据原样保留。
    assert TABLE not in _tables(db_path)
    assert _scalar(db_path, "SELECT COUNT(*) FROM organizations") == 1  # org2 保留
    assert _scalar(db_path, "SELECT COUNT(*) FROM users") == 2  # user1/2 保留

    # 幂等：重复 downgrade / upgrade 不因「表已不存在/已存在」报错。
    command.downgrade(cfg, PREV_REV)
    assert TABLE not in _tables(db_path)
    command.upgrade(cfg, NEW_REV)
    command.upgrade(cfg, NEW_REV)
    assert _column_names(db_path, TABLE) == NEW_COLUMNS


def test_org_pk_is_not_autoincrement_for_schema_checker():
    """MySQL schema checker 不得期待 AUTO_INCREMENT（迁移建表为普通 INTEGER PK）。"""
    import importlib.util

    from sqlalchemy.dialects import mysql

    from app.models.scim import OrganizationScimSettings

    column = OrganizationScimSettings.__table__.c.organization_id
    assert column.primary_key is True
    assert column.autoincrement is False
    assert column.foreign_keys

    spec = importlib.util.spec_from_file_location(
        "check_schema_b37", BACKEND_ROOT / "scripts" / "check_schema.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    _type, _nullable, _default, extra = module._expected_column_spec(
        column, OrganizationScimSettings.__table__, mysql.dialect()
    )
    assert "auto_increment" not in extra

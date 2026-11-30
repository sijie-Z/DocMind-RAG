"""迁移 058（SCIM 2.0 组供应）单头/幂等/约束/级联/往返测试。"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory

from alembic import command

BACKEND_ROOT = Path(__file__).resolve().parents[2]
PREV_REV = "057_scim_provisioning"
NEW_REV = "058_scim_groups"
GROUPS = "organization_scim_groups"
MEMBERS = "organization_scim_group_members"
GROUP_INDEX = "ix_organization_scim_groups_org_updated"
MEMBER_INDEX = "ix_organization_scim_group_members_user"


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


def _index_names(db_path: Path, table: str) -> set[str]:
    with _connect(db_path) as conn:
        rows = conn.execute(f"PRAGMA index_list({table})").fetchall()
    return {row[1] for row in rows}


def _table_names(db_path: Path) -> set[str]:
    with _connect(db_path) as conn:
        rows = conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    return {row[0] for row in rows}


def _seed(db_path: Path) -> None:
    for user_id, name in ((1, "owner"), (2, "member"), (3, "third")):
        _exec(
            db_path,
            "INSERT INTO users "
            "(id, username, email, hashed_password, role, is_active, is_superuser, "
            "created_at, updated_at) "
            "VALUES (?, ?, ?, 'h', 'user', 1, 0, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)",
            (user_id, name, f"{name}@example.com"),
        )
    for org_id, name in ((1, "org-a"), (2, "org-b")):
        _exec(
            db_path,
            "INSERT INTO organizations "
            "(id, name, color, is_private, level, sort_order, owner_id, created_at, updated_at) "
            "VALUES (?, ?, '#18a058', 0, 1, 0, 1, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)",
            (org_id, name),
        )


def _insert_group(
    db_path: Path,
    org_id: int,
    display_name: str,
    external_id: str | None = None,
) -> int:
    with _connect(db_path) as conn:
        cursor = conn.execute(
            f"INSERT INTO {GROUPS} (organization_id, display_name, external_id) VALUES (?, ?, ?)",
            (org_id, display_name, external_id),
        )
        conn.commit()
        return int(cursor.lastrowid)


def _insert_member(db_path: Path, group_id: int, user_id: int) -> None:
    _exec(
        db_path,
        f"INSERT INTO {MEMBERS} (group_id, user_id) VALUES (?, ?)",
        (group_id, user_id),
    )


def test_migration_058_single_head_and_round_trip(tmp_path, monkeypatch):
    from app.core.config import settings

    db_path = tmp_path / "mig_scim_058.db"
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
    assert {GROUPS, MEMBERS} & _table_names(db_path) == set()
    _seed(db_path)
    baseline_tables = _table_names(db_path)
    baseline_user_columns = _columns(db_path, "users")
    baseline_org_columns = _columns(db_path, "organizations")
    baseline_user_row = _scalar(
        db_path, "SELECT id || '|' || username || '|' || email FROM users WHERE id = 1"
    )

    command.upgrade(cfg, NEW_REV)
    assert {GROUPS, MEMBERS} <= _table_names(db_path)
    assert _columns(db_path, GROUPS) == {
        "id",
        "organization_id",
        "display_name",
        "external_id",
        "created_at",
        "updated_at",
    }
    assert _columns(db_path, MEMBERS) == {"id", "group_id", "user_id"}
    assert GROUP_INDEX in _index_names(db_path, GROUPS)
    assert MEMBER_INDEX in _index_names(db_path, MEMBERS)

    # 唯一约束：displayName / externalId 组织内唯一；跨组织可同名。
    group_a = _insert_group(db_path, 1, "Engineering", "ext-eng")
    with pytest.raises(sqlite3.IntegrityError):
        _insert_group(db_path, 1, "Engineering")
    with pytest.raises(sqlite3.IntegrityError):
        _insert_group(db_path, 1, "Other", "ext-eng")
    group_b = _insert_group(db_path, 2, "Engineering", "ext-eng")
    # MySQL 唯一索引允许多个 NULL external_id。
    _insert_group(db_path, 1, "NoExternal-1")
    _insert_group(db_path, 1, "NoExternal-2")

    # 成员唯一 (group_id, user_id)。
    _insert_member(db_path, group_a, 1)
    with pytest.raises(sqlite3.IntegrityError):
        _insert_member(db_path, group_a, 1)
    _insert_member(db_path, group_b, 1)  # 跨组同一用户合法

    # 级联：删除组清成员；删除用户清成员；删除组织清组与成员。
    _exec(db_path, f"DELETE FROM {GROUPS} WHERE id = ?", (group_a,))
    assert _scalar(db_path, f"SELECT COUNT(*) FROM {MEMBERS} WHERE group_id = ?", (group_a,)) == 0
    _exec(db_path, "DELETE FROM users WHERE id = 2")
    assert _scalar(db_path, f"SELECT COUNT(*) FROM {MEMBERS} WHERE user_id = 2") == 0
    _exec(db_path, "DELETE FROM organizations WHERE id = 2")
    assert _scalar(db_path, f"SELECT COUNT(*) FROM {GROUPS} WHERE organization_id = 2") == 0
    assert _scalar(db_path, f"SELECT COUNT(*) FROM {MEMBERS} WHERE group_id = ?", (group_b,)) == 0

    command.downgrade(cfg, PREV_REV)
    # 只删本批对象：两表消失，其它表结构与存量业务数据原样保留。
    assert {GROUPS, MEMBERS} & _table_names(db_path) == set()
    assert _columns(db_path, "users") == baseline_user_columns
    assert _columns(db_path, "organizations") == baseline_org_columns
    assert _table_names(db_path) <= baseline_tables
    assert (
        _scalar(db_path, "SELECT id || '|' || username || '|' || email FROM users WHERE id = 1")
        == baseline_user_row
    )
    assert "organization_scim_tokens" in _table_names(db_path)

    # 幂等：重复 upgrade/downgrade 不因半应用/重复执行报错。
    command.upgrade(cfg, NEW_REV)
    command.upgrade(cfg, NEW_REV)
    assert {GROUPS, MEMBERS} <= _table_names(db_path)
    command.downgrade(cfg, PREV_REV)
    assert {GROUPS, MEMBERS} & _table_names(db_path) == set()
    assert _scalar(db_path, "SELECT COUNT(*) FROM alembic_version") == 1


def test_migration_058_half_application_is_repaired(tmp_path, monkeypatch):
    """半应用：组表已手工建但缺索引时，upgrade 只补缺不报错。"""
    from app.core.config import settings

    db_path = tmp_path / "mig_058_half.db"
    monkeypatch.setattr(settings, "DATABASE_URL", f"sqlite+aiosqlite:///{db_path.as_posix()}")
    cfg = _cfg()
    command.upgrade(cfg, PREV_REV)
    _seed(db_path)
    _exec(
        db_path,
        f"CREATE TABLE {GROUPS} ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "organization_id INTEGER NOT NULL, "
        "display_name VARCHAR(255) NOT NULL, "
        "external_id VARCHAR(255), "
        "created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP, "
        "updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP, "
        "UNIQUE (organization_id, display_name), "
        "UNIQUE (organization_id, external_id))",
    )
    command.upgrade(cfg, NEW_REV)
    assert MEMBERS in _table_names(db_path)
    assert GROUP_INDEX in _index_names(db_path, GROUPS), "半应用表必须补齐缺失索引"
    assert _scalar(db_path, "SELECT COUNT(*) FROM alembic_version") == 1


def test_migration_058_downgrade_skips_missing_tables(tmp_path, monkeypatch):
    """downgrade 只在对象存在时删除，不因某个表缺失而失败。"""
    from app.core.config import settings

    db_path = tmp_path / "mig_058_missing.db"
    monkeypatch.setattr(settings, "DATABASE_URL", f"sqlite+aiosqlite:///{db_path.as_posix()}")
    cfg = _cfg()
    command.upgrade(cfg, NEW_REV)
    _exec(db_path, f"DROP TABLE {GROUPS}")
    command.downgrade(cfg, PREV_REV)
    assert MEMBERS not in _table_names(db_path)


def test_orm_metadata_matches_migration_shape():
    """模型层与迁移同形：两表 + 约束/索引。"""
    import app.models  # noqa: F401
    from app.core.database import Base

    assert GROUPS in Base.metadata.tables
    assert MEMBERS in Base.metadata.tables
    assert set(Base.metadata.tables[GROUPS].columns.keys()) == {
        "id",
        "organization_id",
        "display_name",
        "external_id",
        "created_at",
        "updated_at",
    }
    assert set(Base.metadata.tables[MEMBERS].columns.keys()) == {
        "id",
        "group_id",
        "user_id",
    }
    group_constraints = {
        constraint.name for constraint in Base.metadata.tables[GROUPS].constraints
    }
    assert "uq_organization_scim_groups_org_display" in group_constraints
    assert "uq_organization_scim_groups_org_external" in group_constraints
    member_constraints = {
        constraint.name for constraint in Base.metadata.tables[MEMBERS].constraints
    }
    assert "uq_organization_scim_group_members_group_user" in member_constraints
    assert GROUP_INDEX in {index.name for index in Base.metadata.tables[GROUPS].indexes}
    assert MEMBER_INDEX in {index.name for index in Base.metadata.tables[MEMBERS].indexes}

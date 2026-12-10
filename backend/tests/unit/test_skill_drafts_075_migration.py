"""迁移 075（个人草稿 / 版本脚本 / 组织脚本开关）单头/幂等/往返测试（批次六十）。

覆盖：075 为单 head、链在 074 之后、revision id ≤32；升级创建
``user_skill_drafts`` 与索引、给 ``org_skill_version`` 补脚本三列、给
``organization_settings`` 补 ``skill_scripts_enabled``；重复 upgrade/downgrade
幂等；downgrade 只回收本迁移对象，不丢既有设置行数据。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory

import app.models  # noqa: F401
from alembic import command
from app.core.database import Base

BACKEND_ROOT = Path(__file__).resolve().parents[2]
PREV_REV = "074_workspace_object_ref_index"
NEW_REV = "075_skill_drafts_scripts"
DRAFTS = "user_skill_drafts"
VERSION = "org_skill_version"
SETTINGS = "organization_settings"
DRAFT_COLUMNS = {
    "id",
    "organization_id",
    "user_id",
    "source_skill_id",
    "source_version_no",
    "name",
    "description",
    "payload_json",
    "payload_sha256",
    "script_entry",
    "script_source",
    "script_sha256",
    "status",
    "submitted_skill_id",
    "submitted_version_no",
    "created_at",
    "updated_at",
}
SCRIPT_COLUMNS = {"script_entry", "script_source", "script_sha256"}


def _cfg() -> Config:
    cfg = Config(str(BACKEND_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND_ROOT / "alembic"))
    return cfg


def _tables(db_path: Path) -> set[str]:
    with sqlite3.connect(str(db_path)) as conn:
        return {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def _columns(db_path: Path, table: str) -> set[str]:
    with sqlite3.connect(str(db_path)) as conn:
        return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


def _indexes(db_path: Path, table: str) -> set[str]:
    with sqlite3.connect(str(db_path)) as conn:
        return {row[1] for row in conn.execute(f"PRAGMA index_list({table})")}


def _exec(db_path: Path, sql: str, params: tuple = ()) -> None:
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(sql, params)
        conn.commit()


def _scalar(db_path: Path, sql: str):
    with sqlite3.connect(str(db_path)) as conn:
        row = conn.execute(sql).fetchone()
    return row[0] if row else None


def test_migration_075_single_head_and_roundtrip(tmp_path, monkeypatch):
    from app.core.config import settings

    db_path = tmp_path / "mig_skill_075.db"
    monkeypatch.setattr(settings, "DATABASE_URL", f"sqlite+aiosqlite:///{db_path.as_posix()}")
    cfg = _cfg()

    script = ScriptDirectory.from_config(cfg)
    heads = script.get_heads()
    # 单头 + 075 在 head 祖先链上 + 074 紧邻其前；后续新增迁移时本用例不应因
    # head 前移而红（同 068/069/074 用例模式）。
    assert len(heads) == 1, f"迁移必须单头，实际 {heads}"
    chain = [rev.revision for rev in script.iterate_revisions(heads[0], "base")]
    assert NEW_REV in chain, f"head {heads[0]} 的链上缺少 075"
    assert PREV_REV in chain, f"head {heads[0]} 的链上缺少 074"
    assert chain.index(PREV_REV) == chain.index(NEW_REV) + 1
    assert len(NEW_REV) <= 32

    command.upgrade(cfg, PREV_REV)
    assert DRAFTS not in _tables(db_path)
    assert "skill_scripts_enabled" not in _columns(db_path, SETTINGS)
    assert not (SCRIPT_COLUMNS & _columns(db_path, VERSION))

    command.upgrade(cfg, NEW_REV)
    assert DRAFTS in _tables(db_path)
    assert _columns(db_path, DRAFTS) == DRAFT_COLUMNS
    assert "ix_user_skill_draft_owner" in _indexes(db_path, DRAFTS)
    assert _columns(db_path, VERSION) >= SCRIPT_COLUMNS
    assert "skill_scripts_enabled" in _columns(db_path, SETTINGS)

    # 幂等：重复 upgrade 不报错。
    command.upgrade(cfg, NEW_REV)
    command.upgrade(cfg, NEW_REV)

    # 设置行数据在 downgrade 后必须保留（只删列，不丢行）。
    _exec(
        db_path,
        "INSERT INTO organization_settings (organization_id, retrieval_top_k, skill_scripts_enabled) "
        "VALUES (1, 7, 1)",
    )
    command.downgrade(cfg, PREV_REV)
    assert DRAFTS not in _tables(db_path)
    assert "skill_scripts_enabled" not in _columns(db_path, SETTINGS)
    assert not (SCRIPT_COLUMNS & _columns(db_path, VERSION))
    assert _scalar(db_path, "SELECT retrieval_top_k FROM organization_settings") == 7

    # 重复 downgrade 幂等；再次 upgrade 恢复结构。
    command.downgrade(cfg, PREV_REV)
    command.upgrade(cfg, NEW_REV)
    assert _columns(db_path, DRAFTS) == DRAFT_COLUMNS
    assert "skill_scripts_enabled" in _columns(db_path, SETTINGS)


def test_orm_models_match_migration_075():
    """ORM 列集与迁移/表定义一致，防止 schema 漂移。"""
    assert set(Base.metadata.tables[DRAFTS].columns.keys()) == DRAFT_COLUMNS
    version_cols = set(Base.metadata.tables[VERSION].columns.keys())
    assert version_cols >= SCRIPT_COLUMNS
    settings_cols = set(Base.metadata.tables[SETTINGS].columns.keys())
    assert "skill_scripts_enabled" in settings_cols
    # 草稿表的组织/用户外键必须存在（租户/作者隔离的 DB 级保障之一）。
    fks = {fk.parent.name for fk in Base.metadata.tables[DRAFTS].foreign_keys}
    assert {"organization_id", "user_id", "source_skill_id"} <= fks


def test_migration_075_downgrade_does_not_drop_unrelated_columns(tmp_path, monkeypatch):
    """downgrade 不得删除既有列（如 organization_settings.retrieval_top_k）。"""
    from app.core.config import settings

    db_path = tmp_path / "mig_skill_075_preserve.db"
    monkeypatch.setattr(settings, "DATABASE_URL", f"sqlite+aiosqlite:///{db_path.as_posix()}")
    cfg = _cfg()
    command.upgrade(cfg, NEW_REV)
    before = _columns(db_path, SETTINGS) | _columns(db_path, VERSION)
    command.downgrade(cfg, PREV_REV)
    after = _columns(db_path, SETTINGS) | _columns(db_path, VERSION)
    removed = before - after
    assert removed == {"skill_scripts_enabled"} | SCRIPT_COLUMNS
    # 迁移链回到 074 后 alembic 版本行正确。
    with sqlite3.connect(str(db_path)) as conn:
        assert conn.execute("SELECT version_num FROM alembic_version").fetchone()[0] == PREV_REV

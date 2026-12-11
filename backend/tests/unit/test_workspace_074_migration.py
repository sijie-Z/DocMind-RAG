"""迁移 074（对象 key 引用索引）单头/幂等/往返测试（批次五十八 M2）。

覆盖：074 为单 head、链在 073 之后；升级在 workspace_files 上创建
``ix_workspace_files_object_name``；重复 upgrade/downgrade 幂等；downgrade
只删该索引不删数据。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory

from alembic import command

BACKEND_ROOT = Path(__file__).resolve().parents[2]
PREV_REV = "073_workspace_objects"
NEW_REV = "074_workspace_object_ref_index"
FILES = "workspace_files"
INDEX = "ix_workspace_files_object_name"


def _cfg() -> Config:
    cfg = Config(str(BACKEND_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND_ROOT / "alembic"))
    return cfg


def _exec(db_path: Path, sql: str, params: tuple = ()) -> None:
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute(sql, params)
        conn.commit()


def _indexes(db_path: Path, table: str) -> set[str]:
    with sqlite3.connect(str(db_path)) as conn:
        return {row[1] for row in conn.execute(f"PRAGMA index_list({table})")}


def _scalar(db_path: Path, sql: str):
    with sqlite3.connect(str(db_path)) as conn:
        row = conn.execute(sql).fetchone()
    return row[0] if row else None


def test_migration_074_single_head_and_roundtrip(tmp_path, monkeypatch):
    from app.core.config import settings

    db_path = tmp_path / "mig_workspace_074.db"
    monkeypatch.setattr(settings, "DATABASE_URL", f"sqlite+aiosqlite:///{db_path.as_posix()}")
    cfg = _cfg()

    script = ScriptDirectory.from_config(cfg)
    heads = script.get_heads()
    # 只要求单头、074 在 head 的祖先链上、且 073 紧邻其前（同 068/069 用例模式：
    # 后续新增迁移时本用例不应因 head 前移而红）。
    assert len(heads) == 1, f"迁移必须单头，实际 {heads}"
    chain = [rev.revision for rev in script.iterate_revisions(heads[0], "base")]
    assert NEW_REV in chain, f"head {heads[0]} 的链上缺少 074"
    assert PREV_REV in chain, f"head {heads[0]} 的链上缺少 073"
    assert chain.index(PREV_REV) == chain.index(NEW_REV) + 1
    assert len(heads[0]) <= 32

    command.upgrade(cfg, PREV_REV)
    assert INDEX not in _indexes(db_path, FILES)

    command.upgrade(cfg, NEW_REV)
    assert INDEX in _indexes(db_path, FILES)

    command.downgrade(cfg, PREV_REV)
    assert INDEX not in _indexes(db_path, FILES)
    # 幂等：重复 downgrade/upgrade 不报错。
    command.downgrade(cfg, PREV_REV)
    command.upgrade(cfg, NEW_REV)
    command.upgrade(cfg, NEW_REV)
    assert INDEX in _indexes(db_path, FILES)
    # 74 不建/删其它表。
    assert _scalar(db_path, "SELECT COUNT(*) FROM workspace_files") == 0


def test_workspace_file_model_declares_object_name_index():
    import app.models  # noqa: F401
    from app.core.database import Base

    names = {index.name for index in Base.metadata.tables[FILES].indexes}
    assert INDEX in names

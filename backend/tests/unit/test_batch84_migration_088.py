"""迁移 088（批次八十四）：per-KB 切块配置 + parent/child 分块角色。

覆盖：单 head 087→088；旧 KB 获默认配置（lexical_hash/1200/0/2400）且旧
chunk role=child/parent_id=NULL；新列/索引实际生效（parent/child 行可写）；
重复 upgrade / downgrade 幂等；降级回收新增对象且保留存量行；ORM 与迁移
列/可空性/类型/索引一致。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, inspect

import app.models  # noqa: F401 — 填充 Base.metadata
from alembic import command
from app.core.config import settings
from app.core.database import Base

BACKEND_ROOT = Path(__file__).resolve().parents[2]
PREV_REV = "087_eval_online_loop"
NEW_REV = "088_kb_chunk_config"
KB = "knowledge_bases"
CHUNKS = "document_chunks"

KB_NEW_COLUMNS = {
    "chunk_strategy": ("VARCHAR(20)", False),
    "chunk_size": ("INTEGER", False),
    "chunk_overlap": ("INTEGER", False),
    "parent_chunk_size": ("INTEGER", False),
}
CHUNK_NEW_COLUMNS = {
    "role": ("VARCHAR(16)", False),
    "parent_id": ("VARCHAR(36)", True),
}
NEW_INDEXES = {
    "ix_document_chunks_parent_id",
    "ix_document_chunks_document_role",
}


def _cfg() -> Config:
    cfg = Config(str(BACKEND_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND_ROOT / "alembic"))
    return cfg


def _columns(db_path: Path, table: str) -> dict[str, tuple[str, int, object]]:
    with sqlite3.connect(str(db_path)) as conn:
        rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    return {row[1]: (str(row[2]).upper(), int(row[3]), row[4]) for row in rows}


def _index_names(db_path: Path, table: str) -> set[str]:
    with sqlite3.connect(str(db_path)) as conn:
        return {row[1] for row in conn.execute(f"PRAGMA index_list({table})").fetchall()}


def _seed_legacy(db_path: Path) -> None:
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            "INSERT INTO organizations "
            "(id, name, color, is_private, level, sort_order, owner_id, "
            "created_at, updated_at) "
            "VALUES (1, 'Org88', '#000000', 0, 0, 0, 7, "
            "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
        )
        conn.execute(
            "INSERT INTO knowledge_bases "
            "(id, organization_id, name, description, created_at) "
            "VALUES ('kb-legacy', 1, 'Legacy KB', 'legacy', CURRENT_TIMESTAMP)"
        )
        conn.execute(
            "INSERT INTO document_chunks "
            "(id, document_id, chunk_index, chunk_text, chunk_length) "
            "VALUES ('chunk-legacy', 'doc-legacy', 0, 'legacy chunk body', 17)"
        )
        conn.commit()


def _assert_upgraded(db_path: Path) -> None:
    kb_cols = _columns(db_path, KB)
    chunk_cols = _columns(db_path, CHUNKS)
    for name, (expected_type, nullable) in KB_NEW_COLUMNS.items():
        assert name in kb_cols, f"knowledge_bases 缺少 {name}"
        assert kb_cols[name][0] == expected_type, f"{name} 类型不符: {kb_cols[name][0]}"
        assert bool(kb_cols[name][1]) is (not nullable)
    for name, (expected_type, nullable) in CHUNK_NEW_COLUMNS.items():
        assert name in chunk_cols, f"document_chunks 缺少 {name}"
        assert chunk_cols[name][0] == expected_type
        assert bool(chunk_cols[name][1]) is (not nullable)
    assert _index_names(db_path, CHUNKS) >= NEW_INDEXES

    with sqlite3.connect(str(db_path)) as conn:
        legacy_kb = conn.execute(
            "SELECT chunk_strategy, chunk_size, chunk_overlap, parent_chunk_size "
            "FROM knowledge_bases WHERE id='kb-legacy'"
        ).fetchone()
        assert legacy_kb == ("lexical_hash", 1200, 0, 2400), (
            "旧 KB 升级后必须获得与历史行为一致的默认切块配置"
        )
        legacy_chunk = conn.execute(
            "SELECT role, parent_id, chunk_text FROM document_chunks WHERE id='chunk-legacy'"
        ).fetchone()
        assert legacy_chunk == ("child", None, "legacy chunk body")

        conn.execute(
            "INSERT INTO knowledge_bases "
            "(id, organization_id, name, chunk_strategy, chunk_size, chunk_overlap, "
            "parent_chunk_size, created_at) "
            "VALUES ('kb-pc', 1, 'ParentChild KB', 'parent_child', 600, 50, 2400, "
            "CURRENT_TIMESTAMP)"
        )
        conn.execute(
            "INSERT INTO document_chunks "
            "(id, document_id, chunk_index, chunk_text, chunk_length, role, parent_id) "
            "VALUES ('parent-1', 'doc-legacy', 1, 'parent text', 11, 'parent', NULL)"
        )
        conn.execute(
            "INSERT INTO document_chunks "
            "(id, document_id, chunk_index, chunk_text, chunk_length, role, parent_id) "
            "VALUES ('child-1', 'doc-legacy', 2, 'child text', 10, 'child', 'parent-1')"
        )
        assert conn.execute(
            "SELECT role, parent_id FROM document_chunks WHERE id='child-1'"
        ).fetchone() == ("child", "parent-1")
        conn.rollback()


def _assert_downgraded(db_path: Path) -> None:
    assert not (set(KB_NEW_COLUMNS) & set(_columns(db_path, KB)))
    assert not (set(CHUNK_NEW_COLUMNS) & set(_columns(db_path, CHUNKS)))
    assert not (NEW_INDEXES & _index_names(db_path, CHUNKS))
    with sqlite3.connect(str(db_path)) as conn:
        assert conn.execute("SELECT name FROM knowledge_bases WHERE id='kb-legacy'").fetchone() == (
            "Legacy KB",
        )
        assert conn.execute(
            "SELECT id, chunk_text FROM document_chunks WHERE id='chunk-legacy'"
        ).fetchone() == ("chunk-legacy", "legacy chunk body")


def test_migration_088_single_head_round_trip(tmp_path, monkeypatch):
    db_path = tmp_path / "batch84-migration.db"
    monkeypatch.setattr(settings, "DATABASE_URL", f"sqlite+aiosqlite:///{db_path.as_posix()}")
    cfg = _cfg()

    script = ScriptDirectory.from_config(cfg)
    heads = script.get_heads()
    assert len(heads) == 1, f"迁移必须单头，实际 {heads}"
    chain = [rev.revision for rev in script.iterate_revisions(heads[0], "base")]
    assert NEW_REV in chain and PREV_REV in chain
    assert chain.index(PREV_REV) == chain.index(NEW_REV) + 1, "088 必须紧接 087"
    assert len(NEW_REV) <= 32, "revision id 必须 <= 32"
    assert script.get_revision(NEW_REV).down_revision == PREV_REV

    command.upgrade(cfg, PREV_REV)
    _seed_legacy(db_path)
    assert not (set(KB_NEW_COLUMNS) & set(_columns(db_path, KB)))
    assert not (set(CHUNK_NEW_COLUMNS) & set(_columns(db_path, CHUNKS)))

    command.upgrade(cfg, NEW_REV)
    _assert_upgraded(db_path)
    # 重复 upgrade 幂等。
    command.upgrade(cfg, NEW_REV)
    _assert_upgraded(db_path)

    command.downgrade(cfg, PREV_REV)
    _assert_downgraded(db_path)
    # 重复 downgrade 安全。
    command.downgrade(cfg, PREV_REV)

    command.upgrade(cfg, NEW_REV)
    _assert_upgraded(db_path)


def test_migration_088_orm_parity_with_models(tmp_path, monkeypatch):
    db_path = tmp_path / "batch84-parity.db"
    monkeypatch.setattr(settings, "DATABASE_URL", f"sqlite+aiosqlite:///{db_path.as_posix()}")
    command.upgrade(_cfg(), NEW_REV)

    migrated: dict[str, dict[str, dict]] = {}
    for table in (KB, CHUNKS):
        engine = create_engine(f"sqlite:///{db_path.as_posix()}")
        try:
            cols = inspect(engine).get_columns(table)
        finally:
            engine.dispose()
        migrated[table] = {col["name"]: col for col in cols}

    for table, names in ((KB, KB_NEW_COLUMNS), (CHUNKS, CHUNK_NEW_COLUMNS)):
        model_table = Base.metadata.tables[table]
        for name, (_expected_type, nullable) in names.items():
            assert name in migrated[table], f"迁移缺少 {table}.{name}"
            model_col = model_table.c[name]
            migrated_col = migrated[table][name]
            assert bool(migrated_col["nullable"]) == bool(model_col.nullable) == nullable, (
                f"{table}.{name} 可空性与模型不一致"
            )
            assert str(migrated_col["type"]).upper() == str(model_col.type).upper(), (
                f"{table}.{name} 类型与模型不一致: {migrated_col['type']} vs {model_col.type}"
            )
            assert name in model_table.c

    model_indexes = {index.name for index in Base.metadata.tables[CHUNKS].indexes}
    assert model_indexes >= NEW_INDEXES

    kb = Base.metadata.tables[KB]
    assert str(kb.c.chunk_strategy.default.arg) == "lexical_hash"
    assert str(kb.c.chunk_size.default.arg) == "1200"
    assert str(kb.c.chunk_overlap.default.arg) == "0"
    assert str(kb.c.parent_chunk_size.default.arg) == "2400"
    chunks = Base.metadata.tables[CHUNKS]
    assert str(chunks.c.role.default.arg) == "child"

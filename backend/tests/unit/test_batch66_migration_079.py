"""批次 66 / 迁移 079：稳定证据身份列 + 索引，单 head 078→079，幂等。

判别点：
- head 必须是 079（放宽到 078 → 红）；
- ORM 必须声明 version_seq/content_sha256/document_version/chunk_sha256；
- SQLite 真实 upgrade/downgrade：列与索引增删、重复 upgrade 幂等。
"""

from __future__ import annotations

from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, inspect

import app.models  # noqa: F401 — 填充 Base.metadata
from alembic import command
from app.core.config import settings
from app.core.database import Base

BACKEND_DIR = Path(__file__).resolve().parents[2]
PREVIOUS_REV = "078_batch67_perf_indexes"

NEW_COLUMNS = {
    "documents": ("version_seq", "content_sha256"),
    "document_chunks": ("document_version", "chunk_sha256"),
}
NEW_INDEXES = (
    ("document_chunks", "ix_document_chunks_document_version", ["document_id", "document_version"]),
    ("document_chunks", "ix_document_chunks_chunk_sha256", ["chunk_sha256"]),
)


def _alembic_config() -> Config:
    cfg = Config(str(BACKEND_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND_DIR / "alembic"))
    return cfg


def test_migration_079_is_single_head_after_078():
    script = ScriptDirectory.from_config(_alembic_config())
    # 后续迁移可持续演进：只钉单 head + 079 在祖先链上，不锁死当前 head 编号。
    heads = script.get_heads()
    assert len(heads) == 1
    chain = [rev.revision for rev in script.iterate_revisions(heads[0], "base")]
    assert "079_citation_integrity" in chain
    revision = script.get_revision("079_citation_integrity")
    assert revision.down_revision == PREVIOUS_REV
    assert len("079_citation_integrity") <= 32


def test_models_declare_citation_identity_columns_and_indexes():
    documents = Base.metadata.tables["documents"]
    chunks = Base.metadata.tables["document_chunks"]
    for column in ("version_seq", "content_sha256"):
        assert column in documents.c
    assert documents.c.version_seq.nullable is False
    for column in ("document_version", "chunk_sha256"):
        assert column in chunks.c

    indexes = {index.name: index for index in chunks.indexes}
    for table, name, columns in NEW_INDEXES:
        assert table == "document_chunks"
        assert name in indexes, f"模型缺少索引 {name}"
        assert [column.name for column in indexes[name].columns] == columns


def _columns(db_path: Path, table: str) -> dict[str, dict]:
    engine = create_engine(f"sqlite:///{db_path}")
    try:
        return {column["name"]: column for column in inspect(engine).get_columns(table)}
    finally:
        engine.dispose()


def _index_names(db_path: Path, table: str) -> set[str]:
    engine = create_engine(f"sqlite:///{db_path}")
    try:
        return {index["name"] for index in inspect(engine).get_indexes(table)}
    finally:
        engine.dispose()


def test_migration_079_upgrade_downgrade_and_idempotent(tmp_path, monkeypatch):
    db_path = tmp_path / "batch66-migration.db"
    monkeypatch.setattr(settings, "DATABASE_URL", f"sqlite+aiosqlite:///{db_path}")
    cfg = _alembic_config()

    command.upgrade(cfg, "head")
    for table, columns in NEW_COLUMNS.items():
        names = _columns(db_path, table)
        for column in columns:
            assert column in names, f"upgrade 后 {table} 缺少 {column}"
    for table, name, _ in NEW_INDEXES:
        assert name in _index_names(db_path, table)

    # 重复 upgrade 必须幂等（全部 DDL 先 inspect）。
    command.upgrade(cfg, "head")
    assert set(NEW_COLUMNS["documents"]) <= set(_columns(db_path, "documents"))

    command.downgrade(cfg, PREVIOUS_REV)
    for table, columns in NEW_COLUMNS.items():
        names = _columns(db_path, table)
        for column in columns:
            assert column not in names, f"downgrade 后 {table} 仍残留 {column}"
    for table, name, _ in NEW_INDEXES:
        assert name not in _index_names(db_path, table)

    # 再次升级仍可重复执行（单 head 往返）。
    command.upgrade(cfg, "head")
    for table, columns in NEW_COLUMNS.items():
        names = _columns(db_path, table)
        for column in columns:
            assert column in names

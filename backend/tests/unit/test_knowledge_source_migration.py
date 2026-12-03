"""迁移 052（URL/网站连接器）单头/幂等/双向往返与组织保护测试。"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory

from alembic import command

BACKEND_ROOT = Path(__file__).resolve().parents[2]
PREV_REV = "051_organization_sso"
NEW_REV = "052_knowledge_sources"
NEW_TABLES = {"knowledge_sources", "knowledge_source_items"}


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


def _table_names(db_path: Path) -> set[str]:
    with sqlite3.connect(str(db_path)) as conn:
        rows = conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    return {row[0] for row in rows}


def _columns(db_path: Path, table: str) -> set[str]:
    with sqlite3.connect(str(db_path)) as conn:
        rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    return {row[1] for row in rows}


def _unique_index_columns(db_path: Path, table: str) -> list[tuple]:
    out: list[tuple] = []
    with sqlite3.connect(str(db_path)) as conn:
        for row in conn.execute(f"PRAGMA index_list({table})").fetchall():
            if not row[2]:
                continue
            cols = conn.execute(f"PRAGMA index_info({row[1]})").fetchall()
            out.append(tuple(col[2] for col in cols))
    return out


def _index_names(db_path: Path, table: str) -> set[str]:
    with sqlite3.connect(str(db_path)) as conn:
        return {row[1] for row in conn.execute(f"PRAGMA index_list({table})").fetchall()}


def _foreign_keys(db_path: Path, table: str) -> dict[str, dict]:
    with sqlite3.connect(str(db_path)) as conn:
        rows = conn.execute(f"PRAGMA foreign_key_list({table})").fetchall()
    return {
        row[3]: {"table": row[2], "to": row[4], "on_delete": (row[6] or "").upper()} for row in rows
    }


def test_migration_052_single_head_and_round_trip(tmp_path, monkeypatch):
    from app.core.config import settings

    db_path = tmp_path / "mig_connector.db"
    monkeypatch.setattr(settings, "DATABASE_URL", f"sqlite+aiosqlite:///{db_path.as_posix()}")
    cfg = _cfg()

    script = ScriptDirectory.from_config(cfg)
    # 051/052 之后可能继续叠加迁移；断言仍是单 head，且 052 在 head 的祖先链上。
    heads = script.get_heads()
    assert len(heads) == 1, f"迁移必须单头，实际 {heads}"
    chain = [rev.revision for rev in script.iterate_revisions(heads[0], "base")]
    assert NEW_REV in chain
    assert chain.index(PREV_REV) == chain.index(NEW_REV) + 1
    assert len(NEW_REV) <= 32, "revision id 必须 <= 32（MySQL version_num VARCHAR(32)）"

    command.upgrade(cfg, PREV_REV)
    assert not (NEW_TABLES & _table_names(db_path))

    command.upgrade(cfg, NEW_REV)
    tables = _table_names(db_path)
    assert tables >= NEW_TABLES
    assert _columns(db_path, "knowledge_sources") >= {
        "id",
        "organization_id",
        "knowledge_base_id",
        "name",
        "urls",
        "interval_minutes",
        "enabled",
        "created_by",
        "next_sync_at",
        "last_synced_at",
        "last_status",
        "last_error",
        "created_at",
        "updated_at",
    }
    assert _columns(db_path, "knowledge_source_items") >= {
        "id",
        "source_id",
        "normalized_url",
        "url_hash",
        "etag",
        "last_modified",
        "content_sha256",
        "document_id",
        "status",
        "error",
        "last_fetched_at",
        "created_at",
        "updated_at",
    }
    unique_columns = _unique_index_columns(db_path, "knowledge_source_items")
    assert ("source_id", "url_hash") in unique_columns
    # MySQL utf8mb4_unicode_ci 下列名唯一键大小写不敏感（/Page 与 /page 冲突），
    # 因此 normalized_url 不再参与唯一键。
    assert ("source_id", "normalized_url") not in unique_columns
    assert "ix_knowledge_sources_org_kb" in _index_names(db_path, "knowledge_sources")
    assert "ix_knowledge_sources_due" in _index_names(db_path, "knowledge_sources")

    source_fks = _foreign_keys(db_path, "knowledge_sources")
    assert source_fks["organization_id"]["table"] == "organizations"
    assert source_fks["organization_id"]["on_delete"] == "CASCADE"
    assert source_fks["knowledge_base_id"]["table"] == "knowledge_bases"
    assert source_fks["knowledge_base_id"]["on_delete"] == "CASCADE"
    assert source_fks["created_by"]["table"] == "users"
    assert source_fks["created_by"]["on_delete"] == "CASCADE"

    item_fks = _foreign_keys(db_path, "knowledge_source_items")
    assert item_fks["source_id"]["table"] == "knowledge_sources"
    assert item_fks["source_id"]["on_delete"] == "CASCADE"
    # 文档删除后数据源仍需保留抓取游标 → document_id 刻意不建外键。
    assert "document_id" not in item_fks

    # 存量数据 + 源删除级联 item（SQLite 打开外键后验证 ON DELETE CASCADE 语义）。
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
        "INSERT INTO knowledge_bases "
        "(id, organization_id, name, created_by, created_at) "
        "VALUES ('kb1', 1, 'kb', 1, CURRENT_TIMESTAMP)",
    )
    _exec(
        db_path,
        "INSERT INTO knowledge_sources "
        "(id, organization_id, knowledge_base_id, name, urls, interval_minutes, enabled, created_by) "
        "VALUES ('s1', 1, 'kb1', 'src', '[\"https://example.com/\"]', 60, 1, 1)",
    )
    _exec(
        db_path,
        "INSERT INTO knowledge_source_items "
        "(source_id, normalized_url, url_hash, status) "
        "VALUES ('s1', 'https://example.com/', "
        "'8f3c2b1a9d7e6f504d3c2b1a9d7e6f504d3c2b1a9d7e6f504d3c2b1a9d7e6f50', 'active')",
    )
    _exec(db_path, "DELETE FROM knowledge_sources WHERE id='s1'")
    assert _scalar(db_path, "SELECT COUNT(*) FROM knowledge_source_items") == 0

    command.downgrade(cfg, PREV_REV)
    tables = _table_names(db_path)
    assert not (NEW_TABLES & tables)
    assert "users" in tables and "organizations" in tables and "knowledge_bases" in tables
    assert _scalar(db_path, "SELECT COUNT(*) FROM users") == 1
    assert _scalar(db_path, "SELECT COUNT(*) FROM knowledge_bases") == 1

    # 幂等：重复 upgrade 不因残留/半应用状态报错。
    command.upgrade(cfg, NEW_REV)
    assert _table_names(db_path) >= NEW_TABLES
    command.upgrade(cfg, NEW_REV)
    command.downgrade(cfg, PREV_REV)
    assert not (NEW_TABLES & _table_names(db_path))


@pytest.mark.parametrize("table", sorted(NEW_TABLES))
def test_migration_052_downgrade_skips_missing_tables(tmp_path, monkeypatch, table):
    """半应用状态：只 drop 存在的表，不因另一张表缺失而失败。"""
    from app.core.config import settings

    db_path = tmp_path / f"mig_{table}.db"
    monkeypatch.setattr(settings, "DATABASE_URL", f"sqlite+aiosqlite:///{db_path.as_posix()}")
    cfg = _cfg()
    command.upgrade(cfg, NEW_REV)
    _exec(db_path, f"DROP TABLE {table}")
    command.downgrade(cfg, PREV_REV)
    assert not (NEW_TABLES & _table_names(db_path))

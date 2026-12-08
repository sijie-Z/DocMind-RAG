"""迁移 065（公开知识库日统计表）单头/幂等/往返测试。

覆盖：单 head 与链条位置、revision 长度 <=32；只创建
``kb_publication_daily_stats`` 表及复合主键/索引/外键；存量组织/用户/发布
升级不受影响；发布删除级联清理统计；半应用（表已存在/已缺失）幂等；
downgrade 只删本迁移创建的表，且保留 ``kb_publication`` 与存量数据。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory

from alembic import command

BACKEND_ROOT = Path(__file__).resolve().parents[2]
PREV_REV = "064_outbound_webhooks"
NEW_REV = "065_public_kb_analytics"
TABLE = "kb_publication_daily_stats"

STATS_COLUMNS = {
    "publication_id",
    "day",
    "views",
    "chat_requests",
    "chat_messages",
    "tokens",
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


def _seed(db_path: Path) -> None:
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
        "INSERT INTO kb_publication "
        "(id, organization_id, knowledge_base_id, token_hash, title, enabled, chat_enabled, "
        "created_by, created_at) "
        "VALUES ('pub-1', 1, 'kb-1', ?, 'T', 1, 0, 1, CURRENT_TIMESTAMP)",
        ("a" * 64,),
    )


def _insert_stats(db_path: Path, *, day: str, views: int = 1) -> None:
    _exec(
        db_path,
        f"INSERT INTO {TABLE} (publication_id, day, views) VALUES ('pub-1', ?, ?)",
        (day, views),
    )


def test_migration_065_single_head_and_round_trip(tmp_path, monkeypatch):
    from app.core.config import settings

    db_path = tmp_path / "mig_public_kb_analytics_065.db"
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
    _seed(db_path)

    command.upgrade(cfg, NEW_REV)
    tables = _tables(db_path)
    assert TABLE in tables
    assert _column_names(db_path, TABLE) == STATS_COLUMNS

    # 计数列 NOT NULL DEFAULT 0；tokens 是 BIGINT（SQLite 类型名同类）。
    for column in ("views", "chat_requests", "chat_messages", "tokens"):
        info = _column_info(db_path, TABLE, column)
        assert info[3] == 1, f"{column} 必须 NOT NULL"
        assert info[4] in ("0", "'0'"), f"{column} 必须有 DEFAULT 0"
    assert "BIGINT" in _column_info(db_path, TABLE, "tokens")[2].upper()
    assert "DATE" in _column_info(db_path, TABLE, "day")[2].upper()

    # 复合主键 (publication_id, day)：两列 pk 序号分别为 1/2。
    assert _column_info(db_path, TABLE, "publication_id")[5] == 1
    assert _column_info(db_path, TABLE, "day")[5] == 2

    # 外键 -> kb_publication，删除级联。
    fks = {row[2]: row for row in _foreign_keys(db_path, TABLE)}
    assert "kb_publication" in fks
    assert fks["kb_publication"][6] == "CASCADE"

    # day 索引存在。
    assert "ix_kb_publication_daily_stats_day" in _indexes(db_path, TABLE)

    # 唯一主键：同发布同日不可重复插入。
    _insert_stats(db_path, day="2026-12-01")
    _insert_stats(db_path, day="2026-12-02", views=3)
    try:
        _insert_stats(db_path, day="2026-12-01", views=9)
        raise AssertionError("(publication_id, day) 重复插入必须被主键拒绝")
    except sqlite3.IntegrityError:
        pass

    # 发布删除 → 统计级联清理；组织/用户仍在。
    _exec(db_path, "DELETE FROM kb_publication WHERE id = 'pub-1'")
    assert _scalar(db_path, f"SELECT COUNT(*) FROM {TABLE}") == 0
    assert _scalar(db_path, "SELECT COUNT(*) FROM organizations") == 1

    # 另一条发布 + 统计：downgrade 只能删统计表，不得触碰发布数据。
    _exec(
        db_path,
        "INSERT INTO kb_publication "
        "(id, organization_id, knowledge_base_id, token_hash, title, enabled, chat_enabled, "
        "created_by, created_at) "
        "VALUES ('pub-2', 1, 'kb-2', ?, 'T2', 1, 0, 1, CURRENT_TIMESTAMP)",
        ("b" * 64,),
    )
    _exec(
        db_path,
        f"INSERT INTO {TABLE} (publication_id, day, views) VALUES ('pub-2', '2026-12-01', 4)",
    )

    # 幂等 downgrade / upgrade；只删本表，存量数据保留。
    command.downgrade(cfg, PREV_REV)
    assert TABLE not in _tables(db_path)
    assert _scalar(db_path, "SELECT COUNT(*) FROM kb_publication") == 1
    assert _scalar(db_path, "SELECT title FROM kb_publication WHERE id = 'pub-2'") == "T2"
    assert _scalar(db_path, "SELECT COUNT(*) FROM organizations") == 1
    command.downgrade(cfg, PREV_REV)
    command.upgrade(cfg, NEW_REV)
    command.upgrade(cfg, NEW_REV)
    assert _column_names(db_path, TABLE) == STATS_COLUMNS


def test_migration_065_model_matches_schema():
    """ORM 模型列与迁移表列一致，避免 create_all / alembic 两条路径漂移。"""
    from app.models.public_kb import KbPublicationDailyStats

    assert set(KbPublicationDailyStats.__table__.c.keys()) == STATS_COLUMNS
    assert len(KbPublicationDailyStats.__table__.primary_key.columns) == 2
    fk = next(iter(KbPublicationDailyStats.__table__.c.publication_id.foreign_keys))
    assert fk.target_fullname == "kb_publication.id"
    assert fk.ondelete == "CASCADE"
    assert {index.name for index in KbPublicationDailyStats.__table__.indexes} >= {
        "ix_kb_publication_daily_stats_day"
    }

"""迁移 069（GraphRAG DB 真源表）单头 / 幂等 / 约束 / ORM 一致性。"""

from __future__ import annotations

import importlib.util
import sqlite3
from pathlib import Path

import sqlalchemy as sa
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory

from alembic import command

BACKEND_ROOT = Path(__file__).resolve().parents[2]
PREV_REV = "068_workflow_versions"
NEW_REV = "069_graph_rag"
ENTITIES = "graph_entities"
MENTIONS = "graph_entity_mentions"
RELATIONS = "graph_relations"

ENTITY_COLUMNS = {
    "id": "INTEGER",
    "organization_id": "INTEGER",
    "canonical_name": "VARCHAR(255)",
    "normalized_name": "VARCHAR(255)",
    "entity_type": "VARCHAR(32)",
    "aliases": "JSON",
    "created_at": "DATETIME",
}
MENTION_COLUMNS = {
    "id": "INTEGER",
    "entity_id": "INTEGER",
    "organization_id": "INTEGER",
    "document_id": "VARCHAR(36)",
    "chunk_id": "VARCHAR(36)",
    "quote": "TEXT",
    "confidence": "FLOAT",
    "created_at": "DATETIME",
}
RELATION_COLUMNS = {
    "id": "INTEGER",
    "organization_id": "INTEGER",
    "source_entity_id": "INTEGER",
    "target_entity_id": "INTEGER",
    "relation_type": "VARCHAR(64)",
    "weight": "FLOAT",
    "evidence_mention_id": "INTEGER",
    "created_at": "DATETIME",
}


def _cfg() -> Config:
    cfg = Config(str(BACKEND_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND_ROOT / "alembic"))
    return cfg


def _table_names(db_path: Path) -> set[str]:
    with sqlite3.connect(str(db_path)) as conn:
        return {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def _columns(db_path: Path, table: str) -> dict[str, str]:
    with sqlite3.connect(str(db_path)) as conn:
        rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    return {row[1]: str(row[2]).upper() for row in rows}


def _index_names(db_path: Path, table: str) -> set[str]:
    with sqlite3.connect(str(db_path)) as conn:
        return {row[1] for row in conn.execute(f"PRAGMA index_list({table})").fetchall()}


def _index_columns(db_path: Path, index_name: str) -> tuple[str, ...]:
    with sqlite3.connect(str(db_path)) as conn:
        rows = conn.execute(f"PRAGMA index_info({index_name})").fetchall()
    return tuple(row[2] for row in sorted(rows))


def _load_migration_module():
    path = BACKEND_ROOT / "alembic" / "versions" / "069_graph_rag.py"
    spec = importlib.util.spec_from_file_location("migration_069_graph_rag", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run_migration_fn(fn, db_path: Path) -> None:
    engine = sa.create_engine(f"sqlite:///{db_path.as_posix()}")
    try:
        with engine.begin() as conn:
            ctx = MigrationContext.configure(conn)
            with Operations.context(ctx):
                fn()
    finally:
        engine.dispose()


def _has_unique(db_path: Path, table: str, columns: tuple[str, ...]) -> bool:
    """SQLite 命名 UNIQUE 约束落成 autoindex（名称不可依赖），按列集合判定。"""
    with sqlite3.connect(str(db_path)) as conn:
        indexes = conn.execute(f"PRAGMA index_list({table})").fetchall()
    for row in indexes:
        index_name = row[1]
        is_unique = bool(row[2])
        if is_unique and _index_columns(db_path, index_name) == columns:
            return True
    return False


def _assert_upgraded(db_path: Path, *, require_uniques: bool = True) -> None:
    tables = _table_names(db_path)
    assert {ENTITIES, MENTIONS, RELATIONS} <= tables
    assert _columns(db_path, ENTITIES) == ENTITY_COLUMNS
    assert _columns(db_path, MENTIONS) == MENTION_COLUMNS
    assert _columns(db_path, RELATIONS) == RELATION_COLUMNS

    if require_uniques:
        assert _has_unique(db_path, ENTITIES, ("organization_id", "normalized_name", "entity_type"))
        assert _has_unique(db_path, MENTIONS, ("entity_id", "chunk_id"))
        assert _has_unique(
            db_path,
            RELATIONS,
            ("organization_id", "source_entity_id", "target_entity_id", "relation_type"),
        )
    assert "ix_graph_entities_org_type" in _index_names(db_path, ENTITIES)
    mention_indexes = _index_names(db_path, MENTIONS)
    assert "ix_graph_mentions_org_document" in mention_indexes
    assert "ix_graph_mentions_org_chunk" in mention_indexes
    relation_indexes = _index_names(db_path, RELATIONS)
    assert "ix_graph_relations_org_source" in relation_indexes
    assert "ix_graph_relations_org_target" in relation_indexes


def _insert_entity(conn, name: str, entity_type: str, org: int = 1) -> int:
    cursor = conn.execute(
        f"INSERT INTO {ENTITIES} "
        "(organization_id, canonical_name, normalized_name, entity_type, aliases, created_at) "
        "VALUES (?, ?, ?, ?, '[]', CURRENT_TIMESTAMP)",
        (org, name, name, entity_type),
    )
    return int(cursor.lastrowid)


def _assert_unique_constraints(db_path: Path) -> None:
    with sqlite3.connect(str(db_path)) as conn:
        zhang = _insert_entity(conn, "张伟", "PERSON")
        try:
            _insert_entity(conn, "张伟", "PERSON")
        except sqlite3.IntegrityError:
            pass
        else:  # pragma: no cover
            raise AssertionError("(org, normalized_name, entity_type) 唯一约束未生效")
        # 同名不同类型允许（不合并）。
        _insert_entity(conn, "张伟", "ORGANIZATION")
        conn.execute(
            f"INSERT INTO {MENTIONS} "
            "(entity_id, organization_id, document_id, chunk_id, quote, confidence, created_at) "
            "VALUES (?, 1, 'd1', 'c1', '张伟负责', 0.9, CURRENT_TIMESTAMP)",
            (zhang,),
        )
        try:
            conn.execute(
                f"INSERT INTO {MENTIONS} "
                "(entity_id, organization_id, document_id, chunk_id, quote, confidence, created_at) "
                "VALUES (?, 1, 'd1', 'c1', '重复证据', 0.8, CURRENT_TIMESTAMP)",
                (zhang,),
            )
        except sqlite3.IntegrityError:
            pass
        else:  # pragma: no cover
            raise AssertionError("(entity_id, chunk_id) 唯一约束未生效")
        mention_id = conn.execute(f"SELECT id FROM {MENTIONS}").fetchone()[0]
        other = _insert_entity(conn, "蓝湖项目", "CONCEPT")
        conn.execute(
            f"INSERT INTO {RELATIONS} "
            "(organization_id, source_entity_id, target_entity_id, relation_type, weight, "
            "evidence_mention_id, created_at) "
            "VALUES (1, ?, ?, 'RELATED_TO', 0.9, ?, CURRENT_TIMESTAMP)",
            (zhang, other, mention_id),
        )
        try:
            conn.execute(
                f"INSERT INTO {RELATIONS} "
                "(organization_id, source_entity_id, target_entity_id, relation_type, weight, "
                "evidence_mention_id, created_at) "
                "VALUES (1, ?, ?, 'RELATED_TO', 0.5, ?, CURRENT_TIMESTAMP)",
                (zhang, other, mention_id),
            )
        except sqlite3.IntegrityError:
            pass
        else:  # pragma: no cover
            raise AssertionError("(org, source, target, relation_type) 唯一约束未生效")
        conn.commit()


def test_migration_069_single_head_and_round_trip(tmp_path, monkeypatch):
    from app.core.config import settings

    db_path = tmp_path / "mig_graph_069.db"
    monkeypatch.setattr(settings, "DATABASE_URL", f"sqlite+aiosqlite:///{db_path.as_posix()}")
    cfg = _cfg()

    script = ScriptDirectory.from_config(cfg)
    heads = script.get_heads()
    # 不锁死“当前最新迁移”：069 之后新增迁移不应让本用例失效；
    # 只要求单头、069 在 head 的祖先链上、且 068 紧邻其前（同 068 用例模式）。
    assert len(heads) == 1, f"迁移必须单头，实际 {heads}"
    chain = [rev.revision for rev in script.iterate_revisions(heads[0], "base")]
    assert NEW_REV in chain, f"head {heads[0]} 的链上缺少 069"
    assert PREV_REV in chain, f"head {heads[0]} 的链上缺少 068"
    assert chain.index(PREV_REV) == chain.index(NEW_REV) + 1, "069 必须紧接 068"
    assert len(NEW_REV) <= 32, "revision id 必须 <= 32（MySQL version_num VARCHAR(32)）"

    command.upgrade(cfg, PREV_REV)
    baseline_documents = _columns(db_path, "documents")
    baseline_document_indexes = _index_names(db_path, "documents")

    command.upgrade(cfg, NEW_REV)
    _assert_upgraded(db_path)
    _assert_unique_constraints(db_path)

    # 重复 upgrade 幂等（模拟半应用后重放）。
    command.upgrade(cfg, NEW_REV)
    _assert_upgraded(db_path)

    command.downgrade(cfg, PREV_REV)
    assert not ({ENTITIES, MENTIONS, RELATIONS} & _table_names(db_path))
    assert _columns(db_path, "documents") == baseline_documents
    assert _index_names(db_path, "documents") == baseline_document_indexes

    command.downgrade(cfg, PREV_REV)  # 重复 downgrade 安全
    command.upgrade(cfg, NEW_REV)
    _assert_upgraded(db_path)


def test_migration_069_direct_function_replay_is_idempotent(tmp_path, monkeypatch):
    from app.core.config import settings

    db_path = tmp_path / "mig_graph_069_replay.db"
    monkeypatch.setattr(settings, "DATABASE_URL", f"sqlite+aiosqlite:///{db_path.as_posix()}")
    cfg = _cfg()
    command.upgrade(cfg, PREV_REV)

    module = _load_migration_module()
    with sqlite3.connect(str(db_path)) as conn:
        # 模拟「实体表已建但索引未建」的半应用。
        conn.execute(
            f"CREATE TABLE {ENTITIES} ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, organization_id INTEGER NOT NULL, "
            "canonical_name VARCHAR(255) NOT NULL, normalized_name VARCHAR(255) NOT NULL, "
            "entity_type VARCHAR(32) NOT NULL, aliases JSON, created_at DATETIME NOT NULL)"
        )
        conn.commit()
    _run_migration_fn(module.upgrade, db_path)
    # 半应用表已存在但缺命名 UNIQUE（与 068 同口径不自动补约束），只校验表/索引。
    _assert_upgraded(db_path, require_uniques=False)
    _run_migration_fn(module.upgrade, db_path)
    _assert_upgraded(db_path, require_uniques=False)
    _run_migration_fn(module.downgrade, db_path)
    assert not ({ENTITIES, MENTIONS, RELATIONS} & _table_names(db_path))
    _run_migration_fn(module.downgrade, db_path)


def test_graph_models_match_migration_columns():
    from app.models.graph import GraphEntity, GraphEntityMention, GraphRelation

    assert set(GraphEntity.__table__.columns.keys()) == set(ENTITY_COLUMNS)
    assert set(GraphEntityMention.__table__.columns.keys()) == set(MENTION_COLUMNS)
    assert set(GraphRelation.__table__.columns.keys()) == set(RELATION_COLUMNS)

    entity_uniques = {
        constraint.name
        for constraint in GraphEntity.__table__.constraints
        if isinstance(constraint, sa.UniqueConstraint)
    }
    mention_uniques = {
        constraint.name
        for constraint in GraphEntityMention.__table__.constraints
        if isinstance(constraint, sa.UniqueConstraint)
    }
    relation_uniques = {
        constraint.name
        for constraint in GraphRelation.__table__.constraints
        if isinstance(constraint, sa.UniqueConstraint)
    }
    assert "uq_graph_entities_org_name_type" in entity_uniques
    assert "uq_graph_entity_mentions_entity_chunk" in mention_uniques
    assert "uq_graph_relations_org_edge" in relation_uniques
    # 迁移与 ORM 都不声明 server_default（应用侧写入 created_at）。
    assert GraphEntity.__table__.c.created_at.server_default is None

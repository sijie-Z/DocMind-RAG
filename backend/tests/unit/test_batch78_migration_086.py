"""批次 78 / 迁移 086：单 head 085→086、幂等往返、模型/迁移列一致。"""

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
PREVIOUS_REV = "085_approval_ledger"
NEW_REV = "086_identity_reliability"

NEW_COLUMNS = {
    "organization_settings": {
        "require_mfa",
        "email_notify_approval",
        "email_notify_budget",
    },
    "user_settings": {"email_notify_approval", "email_notify_budget"},
    "notification_outbox": {"claimed_until"},
}
DUE_INDEX = "ix_notification_outbox_due"


def _alembic_config() -> Config:
    cfg = Config(str(BACKEND_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND_DIR / "alembic"))
    return cfg


def _columns(db_path: Path, table: str) -> set[str]:
    engine = create_engine(f"sqlite:///{db_path}")
    try:
        return {column["name"] for column in inspect(engine).get_columns(table)}
    finally:
        engine.dispose()


def _index_names(db_path: Path, table: str) -> set[str]:
    engine = create_engine(f"sqlite:///{db_path}")
    try:
        return {index["name"] for index in inspect(engine).get_indexes(table)}
    finally:
        engine.dispose()


def test_migration_086_is_single_head_after_085():
    script = ScriptDirectory.from_config(_alembic_config())
    heads = script.get_heads()
    assert len(heads) == 1
    chain = [rev.revision for rev in script.iterate_revisions(heads[0], "base")]
    assert NEW_REV in chain
    revision = script.get_revision(NEW_REV)
    assert revision.down_revision == PREVIOUS_REV
    assert len(NEW_REV) <= 32


def test_models_declare_batch78_columns_and_index():
    for table, columns in NEW_COLUMNS.items():
        model_table = Base.metadata.tables[table]
        missing = columns - set(model_table.c.keys())
        assert not missing, f"{table} 缺少列 {sorted(missing)}"
    outbox_indexes = {index.name for index in Base.metadata.tables["notification_outbox"].indexes}
    assert DUE_INDEX in outbox_indexes


def test_migration_086_upgrade_downgrade_and_upgrade_again(tmp_path, monkeypatch):
    db_path = tmp_path / "batch78-migration.db"
    monkeypatch.setattr(settings, "DATABASE_URL", f"sqlite+aiosqlite:///{db_path}")
    cfg = _alembic_config()

    command.upgrade(cfg, "head")
    for table, columns in NEW_COLUMNS.items():
        assert columns <= _columns(db_path, table), f"upgrade 后 {table} 缺列"
    assert DUE_INDEX in _index_names(db_path, "notification_outbox")

    command.downgrade(cfg, PREVIOUS_REV)
    for table, columns in NEW_COLUMNS.items():
        assert not (columns & _columns(db_path, table)), f"downgrade 后 {table} 仍有新列"
    assert DUE_INDEX not in _index_names(db_path, "notification_outbox")

    # 双级往返可重放（幂等：先 inspect 再 DDL）。
    command.upgrade(cfg, "head")
    for table, columns in NEW_COLUMNS.items():
        assert columns <= _columns(db_path, table)


def test_migration_086_columns_match_models(tmp_path, monkeypatch):
    """迁移产物与 Base.metadata 的列名/可空性一致（schema parity 轻量版）。"""
    db_path = tmp_path / "batch78-parity.db"
    monkeypatch.setattr(settings, "DATABASE_URL", f"sqlite+aiosqlite:///{db_path}")
    command.upgrade(_alembic_config(), "head")

    engine = create_engine(f"sqlite:///{db_path}")
    try:
        inspector = inspect(engine)
        for table, columns in NEW_COLUMNS.items():
            migrated = {column["name"]: column for column in inspector.get_columns(table)}
            model_table = Base.metadata.tables[table]
            for column in columns:
                assert column in migrated
                model_column = model_table.c[column]
                assert bool(migrated[column]["nullable"]) == bool(model_column.nullable), (
                    f"{table}.{column} 可空性与模型不一致"
                )
    finally:
        engine.dispose()

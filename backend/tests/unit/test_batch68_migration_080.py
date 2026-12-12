"""批次 68 / 迁移 080：身份与通知表、SMTP 列、单 head 079→080、幂等。"""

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
PREVIOUS_REV = "079_citation_integrity"
NEW_REV = "080_batch68_identity"

NEW_TABLES = (
    "user_mfa",
    "password_reset_tokens",
    "org_invitations",
    "notification_outbox",
)
SMTP_COLUMNS = (
    "smtp_host",
    "smtp_port",
    "smtp_username",
    "smtp_password_encrypted",
    "smtp_from_email",
    "smtp_from_name",
    "smtp_use_tls",
)


def _alembic_config() -> Config:
    cfg = Config(str(BACKEND_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND_DIR / "alembic"))
    return cfg


def test_migration_080_is_single_head_after_079():
    script = ScriptDirectory.from_config(_alembic_config())
    # 后续迁移（081…）演进后仍必须单 head；080 保持在祖先链上。
    heads = script.get_heads()
    assert len(heads) == 1
    chain = [rev.revision for rev in script.iterate_revisions(heads[0], "base")]
    assert NEW_REV in chain
    revision = script.get_revision(NEW_REV)
    assert revision.down_revision == PREVIOUS_REV
    assert len(NEW_REV) <= 32


def test_models_declare_identity_tables_and_indexes():
    for table in NEW_TABLES:
        assert table in Base.metadata.tables, f"模型缺少表 {table}"
    settings_table = Base.metadata.tables["organization_settings"]
    for column in SMTP_COLUMNS:
        assert column in settings_table.c, f"模型缺少 organization_settings.{column}"
    assert "password_changed_at" in Base.metadata.tables["users"].c
    assert "recovery_version" in Base.metadata.tables["user_mfa"].c

    expected_indexes = {
        "user_mfa": {"ix_user_mfa_user_id"},
        "password_reset_tokens": {
            "ix_password_reset_tokens_user_id",
            "ix_password_reset_tokens_token_hash",
        },
        "org_invitations": {
            "ix_org_invitations_organization_id",
            "ix_org_invitations_email",
            "ix_org_invitations_token_hash",
        },
        "notification_outbox": {
            "ix_notification_outbox_organization_id",
            "ix_notification_outbox_status",
            "ix_notification_outbox_next_retry_at",
        },
    }
    for table, names in expected_indexes.items():
        indexes = {index.name for index in Base.metadata.tables[table].indexes}
        assert names <= indexes, f"{table} 缺少索引 {sorted(names - indexes)}"


def _columns(db_path: Path, table: str) -> set[str]:
    engine = create_engine(f"sqlite:///{db_path}")
    try:
        return {column["name"] for column in inspect(engine).get_columns(table)}
    finally:
        engine.dispose()


def _tables(db_path: Path) -> set[str]:
    engine = create_engine(f"sqlite:///{db_path}")
    try:
        return set(inspect(engine).get_table_names())
    finally:
        engine.dispose()


def _index_names(db_path: Path, table: str) -> set[str]:
    engine = create_engine(f"sqlite:///{db_path}")
    try:
        return {index["name"] for index in inspect(engine).get_indexes(table)}
    finally:
        engine.dispose()


def test_migration_080_upgrade_downgrade_and_idempotent(tmp_path, monkeypatch):
    db_path = tmp_path / "batch68-migration.db"
    monkeypatch.setattr(settings, "DATABASE_URL", f"sqlite+aiosqlite:///{db_path}")
    cfg = _alembic_config()

    command.upgrade(cfg, "head")
    tables = _tables(db_path)
    for table in NEW_TABLES:
        assert table in tables, f"upgrade 后缺少表 {table}"
    assert set(SMTP_COLUMNS) <= _columns(db_path, "organization_settings")
    assert "password_changed_at" in _columns(db_path, "users")
    assert "recovery_version" in _columns(db_path, "user_mfa")
    assert "ix_org_invitations_token_hash" in _index_names(db_path, "org_invitations")
    assert "ix_notification_outbox_status" in _index_names(db_path, "notification_outbox")

    # 重复 upgrade 幂等。
    command.upgrade(cfg, "head")
    assert set(NEW_TABLES) <= _tables(db_path)

    command.downgrade(cfg, PREVIOUS_REV)
    remaining = _tables(db_path)
    for table in NEW_TABLES:
        assert table not in remaining, f"downgrade 后仍残留表 {table}"
    assert not (set(SMTP_COLUMNS) & _columns(db_path, "organization_settings"))
    assert "password_changed_at" not in _columns(db_path, "users")

    # 再次升级仍可重复执行（单 head 往返）。
    command.upgrade(cfg, "head")
    assert set(NEW_TABLES) <= _tables(db_path)

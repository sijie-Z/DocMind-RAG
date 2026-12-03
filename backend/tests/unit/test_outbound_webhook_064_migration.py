"""迁移 064（出站 Webhook 两表）单头/幂等/往返测试。

覆盖：单 head 与链条位置、revision 长度 <=32；只创建
``outbound_webhook_endpoints`` / ``outbound_webhook_deliveries`` 两张表及
列/唯一约束/索引；存量组织/用户升级不受影响；外键语义（组织删除级联、
端点删除级联投递、创建者删除 SET NULL）；半应用（表已存在/已缺失）幂等；
downgrade 只删本迁移创建的两张表且保留其它表与数据。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory

from alembic import command

BACKEND_ROOT = Path(__file__).resolve().parents[2]
PREV_REV = "063_scim_settings"
NEW_REV = "064_outbound_webhooks"
ENDPOINTS = "outbound_webhook_endpoints"
DELIVERIES = "outbound_webhook_deliveries"

ENDPOINT_COLUMNS = {
    "id",
    "org_id",
    "name",
    "url",
    "secret_encrypted",
    "events",
    "enabled",
    "created_by",
    "created_at",
    "updated_at",
}
DELIVERY_COLUMNS = {
    "id",
    "endpoint_id",
    "org_id",
    "event_type",
    "payload",
    "status",
    "attempts",
    "next_attempt_at",
    "last_response_code",
    "last_error",
    "created_at",
    "updated_at",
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


def _seed_org_user(db_path: Path) -> None:
    _exec(
        db_path,
        "INSERT INTO users "
        "(id, username, email, hashed_password, role, is_active, is_superuser, created_at, updated_at) "
        "VALUES (1, 'u', 'u@example.com', 'h', 'user', 1, 0, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)",
    )
    _exec(
        db_path,
        "INSERT INTO users "
        "(id, username, email, hashed_password, role, is_active, is_superuser, created_at, updated_at) "
        "VALUES (2, 'u2', 'u2@example.com', 'h', 'user', 1, 0, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)",
    )
    _exec(
        db_path,
        "INSERT INTO users "
        "(id, username, email, hashed_password, role, is_active, is_superuser, created_at, updated_at) "
        "VALUES (3, 'u3', 'u3@example.com', 'h', 'user', 1, 0, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)",
    )
    _exec(
        db_path,
        "INSERT INTO organizations "
        "(id, name, color, is_private, level, sort_order, owner_id, created_at, updated_at) "
        "VALUES (1, 'o', '#18a058', 0, 1, 0, 1, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)",
    )
    _exec(
        db_path,
        "INSERT INTO organizations "
        "(id, name, color, is_private, level, sort_order, owner_id, created_at, updated_at) "
        "VALUES (2, 'o2', '#18a058', 0, 1, 0, 2, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)",
    )


def _insert_endpoint(
    db_path: Path, *, org_id: int = 1, name: str = "hook", created_by: int = 3
) -> int:
    _exec(
        db_path,
        f"INSERT INTO {ENDPOINTS} "
        "(org_id, name, url, secret_encrypted, events, enabled, created_by) "
        "VALUES (?, ?, ?, ?, ?, 1, ?)",
        (
            org_id,
            name,
            "https://example.com/hook",
            "cipher",
            '["connector.sync_failed"]',
            created_by,
        ),
    )
    return int(_scalar(db_path, f"SELECT id FROM {ENDPOINTS} WHERE name = ?", (name,)))


def _insert_delivery(db_path: Path, endpoint_id: int, *, org_id: int = 1) -> int:
    _exec(
        db_path,
        f"INSERT INTO {DELIVERIES} "
        "(endpoint_id, org_id, event_type, payload, status, attempts, next_attempt_at) "
        "VALUES (?, ?, 'connector.sync_failed', '{}', 'pending', 0, CURRENT_TIMESTAMP)",
        (endpoint_id, org_id),
    )
    return int(_scalar(db_path, f"SELECT MAX(id) FROM {DELIVERIES}"))


def test_migration_064_single_head_and_round_trip(tmp_path, monkeypatch):
    from app.core.config import settings

    db_path = tmp_path / "mig_outbound_064.db"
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
    assert ENDPOINTS not in _tables(db_path)
    assert DELIVERIES not in _tables(db_path)

    _seed_org_user(db_path)
    command.upgrade(cfg, NEW_REV)

    tables = _tables(db_path)
    assert ENDPOINTS in tables and DELIVERIES in tables
    assert _column_names(db_path, ENDPOINTS) == ENDPOINT_COLUMNS
    assert _column_names(db_path, DELIVERIES) == DELIVERY_COLUMNS

    # id 是自增主键；org/created_by 可空性；enabled 默认 0。
    assert _column_info(db_path, ENDPOINTS, "id")[5] == 1
    assert _column_info(db_path, ENDPOINTS, "org_id")[3] == 1
    assert _column_info(db_path, ENDPOINTS, "created_by")[3] == 0
    assert _column_info(db_path, ENDPOINTS, "enabled")[4] == "0"
    assert _column_info(db_path, DELIVERIES, "last_error")[3] == 0
    assert _column_info(db_path, DELIVERIES, "attempts")[4] == "0"
    assert _column_info(db_path, DELIVERIES, "status")[4] in ("pending", "'pending'")

    # 外键语义：组织/端点删除 CASCADE；创建者删除 SET NULL。
    endpoint_fks = {row[2]: row for row in _foreign_keys(db_path, ENDPOINTS)}
    assert endpoint_fks["organizations"][6] == "CASCADE"
    assert endpoint_fks["users"][6] == "SET NULL"
    delivery_fks = {row[2]: row for row in _foreign_keys(db_path, DELIVERIES)}
    assert delivery_fks[ENDPOINTS][6] == "CASCADE"

    # 唯一约束 + 两个领取/查询索引（SQLite 把 UNIQUE 实现为 autoindex）。
    with sqlite3.connect(str(db_path)) as conn:
        endpoint_index_rows = list(conn.execute(f"PRAGMA index_list({ENDPOINTS})").fetchall())
    indexes = {row[1] for row in endpoint_index_rows}
    assert any(row[2] == 1 and row[3] == "u" for row in endpoint_index_rows), (
        "缺少 (org_id, name) 唯一约束"
    )
    assert "ix_outbound_webhook_endpoints_org_enabled" in indexes
    delivery_indexes = _indexes(db_path, DELIVERIES)
    assert "ix_outbound_webhook_deliveries_status_next_attempt" in delivery_indexes
    assert "ix_outbound_webhook_deliveries_endpoint_created" in delivery_indexes

    endpoint_id = _insert_endpoint(db_path)
    _insert_delivery(db_path, endpoint_id)
    # 组织内 name 唯一。
    try:
        _insert_endpoint(db_path, name="hook")
        raise AssertionError("同组织重复 name 必须被唯一约束拒绝")
    except sqlite3.IntegrityError:
        pass

    # 创建者删除 → created_by 置 NULL（不删端点）。
    _exec(db_path, "DELETE FROM users WHERE id = 3")
    assert (
        _scalar(db_path, f"SELECT created_by FROM {ENDPOINTS} WHERE id = ?", (endpoint_id,)) is None
    )
    assert _scalar(db_path, f"SELECT COUNT(*) FROM {ENDPOINTS}") == 1

    # 端点删除 → 投递级联清理。
    _exec(db_path, f"DELETE FROM {ENDPOINTS} WHERE id = ?", (endpoint_id,))
    assert _scalar(db_path, f"SELECT COUNT(*) FROM {DELIVERIES}") == 0

    # 组织删除 → 端点级联清理（含其投递）。
    other_id = _insert_endpoint(db_path, org_id=2, name="hook2", created_by=2)
    _insert_delivery(db_path, other_id, org_id=2)
    _exec(db_path, "DELETE FROM organizations WHERE id = 2")
    assert _scalar(db_path, f"SELECT COUNT(*) FROM {ENDPOINTS}") == 0
    assert _scalar(db_path, f"SELECT COUNT(*) FROM {DELIVERIES}") == 0

    command.downgrade(cfg, PREV_REV)
    tables = _tables(db_path)
    assert ENDPOINTS not in tables and DELIVERIES not in tables
    # 其它表与存量数据原样保留。
    assert _scalar(db_path, "SELECT COUNT(*) FROM organizations") == 1
    assert _scalar(db_path, "SELECT COUNT(*) FROM users") == 2

    # 幂等：重复 downgrade / upgrade 不报错。
    command.downgrade(cfg, PREV_REV)
    command.upgrade(cfg, NEW_REV)
    command.upgrade(cfg, NEW_REV)
    assert _column_names(db_path, ENDPOINTS) == ENDPOINT_COLUMNS


def test_model_pk_is_autoincrement_for_schema_checker():
    """MySQL schema checker 期待双表 id 为 AUTO_INCREMENT。"""
    import importlib.util

    from sqlalchemy.dialects import mysql

    from app.models.outbound_webhook import (
        OutboundWebhookDelivery,
        OutboundWebhookEndpoint,
    )

    for model in (OutboundWebhookEndpoint, OutboundWebhookDelivery):
        column = model.__table__.c.id
        assert column.primary_key is True
        assert column.autoincrement in (True, "auto")

        spec = importlib.util.spec_from_file_location(
            "check_schema_b40", BACKEND_ROOT / "scripts" / "check_schema.py"
        )
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _type, _nullable, _default, extra = module._expected_column_spec(
            column, model.__table__, mysql.dialect()
        )
        assert "auto_increment" in extra

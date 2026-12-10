"""迁移 071（IM 网关三表）单头/幂等/往返测试（批次五十七）。

覆盖：单 head 与链条位置（070→071）、revision 长度 <=32；只创建三张 IM 表及
列/唯一约束/索引；存量组织/用户升级不受影响；外键语义（组织/渠道删除级联、
用户删除 SET NULL）；重复 upgrade/downgrade 幂等；downgrade 只删本迁移表。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory

from alembic import command

BACKEND_ROOT = Path(__file__).resolve().parents[2]
PREV_REV = "070_mcp_lifecycle"
NEW_REV = "071_im_gateway"
CONFIGS = "im_channel_configs"
BINDINGS = "im_channel_bindings"
EVENTS = "im_inbound_events"

CONFIG_COLUMNS = {
    "id",
    "organization_id",
    "provider",
    "name",
    "app_id",
    "app_secret_encrypted",
    "signing_secret_encrypted",
    "verification_token_encrypted",
    "enabled",
    "created_by",
    "created_at",
    "updated_at",
}
BINDING_COLUMNS = {
    "id",
    "organization_id",
    "channel_id",
    "external_tenant_id",
    "external_chat_id",
    "external_user_id",
    "docmind_user_id",
    "default_agent_id",
    "session_mode",
    "created_at",
}
EVENT_COLUMNS = {
    "id",
    "channel_id",
    "organization_id",
    "provider",
    "event_id",
    "event_type",
    "status",
    "payload_hash",
    "payload_encrypted",
    "external_tenant_id",
    "external_chat_id",
    "external_user_id",
    "binding_status",
    "reply_kind",
    "reply_text_encrypted",
    "reply_idempotency_key",
    "reply_attempts",
    "reply_error",
    "reply_next_attempt_at",
    "last_error_code",
    "attempts",
    "processing_token",
    "lease_version",
    "processing_started_at",
    "received_at",
    "processed_at",
    "reply_sent_at",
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
        "VALUES (3, 'mapped', 'm@example.com', 'h', 'user', 1, 0, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)",
    )
    _exec(
        db_path,
        "INSERT INTO organizations "
        "(id, name, color, is_private, level, sort_order, owner_id, created_at, updated_at) "
        "VALUES (1, 'o', '#18a058', 0, 1, 0, 1, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)",
    )


def _insert_channel(db_path: Path, *, org_id: int = 1, name: str = "feishu-main") -> str:
    _exec(
        db_path,
        f"INSERT INTO {CONFIGS} "
        "(id, organization_id, provider, name, app_id, app_secret_encrypted, enabled, created_by) "
        "VALUES ('c1', ?, 'feishu', ?, 'cli_1', 'cipher', 1, 3)",
        (org_id, name),
    )
    return "c1"


def _insert_binding(db_path: Path, channel_id: str, *, org_id: int = 1) -> str:
    _exec(
        db_path,
        f"INSERT INTO {BINDINGS} "
        "(id, organization_id, channel_id, external_tenant_id, external_chat_id, "
        "external_user_id, docmind_user_id, session_mode) "
        "VALUES ('b1', ?, ?, 't1', 'chat1', 'user1', 3, 'per_user')",
        (org_id, channel_id),
    )
    return "b1"


def _insert_event(db_path: Path, channel_id: str, *, org_id: int = 1) -> str:
    _exec(
        db_path,
        f"INSERT INTO {EVENTS} "
        "(id, channel_id, organization_id, provider, event_id, status, payload_hash) "
        "VALUES ('e1', ?, ?, 'feishu', 'evt1', 'received', 'hash')",
        (channel_id, org_id),
    )
    return "e1"


def test_migration_071_single_head_and_round_trip(tmp_path, monkeypatch):
    from app.core.config import settings

    db_path = tmp_path / "mig_im_071.db"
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
    assert CONFIGS not in _tables(db_path)
    assert BINDINGS not in _tables(db_path)
    assert EVENTS not in _tables(db_path)

    _seed_org_user(db_path)
    command.upgrade(cfg, NEW_REV)

    tables = _tables(db_path)
    assert {CONFIGS, BINDINGS, EVENTS} <= tables
    assert _column_names(db_path, CONFIGS) == CONFIG_COLUMNS
    assert _column_names(db_path, BINDINGS) == BINDING_COLUMNS
    assert _column_names(db_path, EVENTS) == EVENT_COLUMNS

    # 可空性/默认值：密钥可空（signing/verification）；app secret 非空；
    # 状态/尝试次数/租约代数/会话模式有服务端默认。
    assert _column_info(db_path, CONFIGS, "app_secret_encrypted")[3] == 1
    assert _column_info(db_path, CONFIGS, "signing_secret_encrypted")[3] == 0
    assert _column_info(db_path, CONFIGS, "enabled")[4] in ("0", "'0'")
    assert _column_info(db_path, BINDINGS, "docmind_user_id")[3] == 0
    assert _column_info(db_path, BINDINGS, "session_mode")[4] in ("per_user", "'per_user'")
    assert _column_info(db_path, EVENTS, "status")[4] in ("received", "'received'")
    assert _column_info(db_path, EVENTS, "attempts")[4] in ("0", "'0'")
    assert _column_info(db_path, EVENTS, "lease_version")[4] in ("0", "'0'")
    assert _column_info(db_path, EVENTS, "payload_encrypted")[3] == 0

    # 外键语义：组织/渠道删除 CASCADE；用户删除 SET NULL。
    config_fks = {row[2]: row for row in _foreign_keys(db_path, CONFIGS)}
    assert config_fks["organizations"][6] == "CASCADE"
    assert config_fks["users"][6] == "SET NULL"
    binding_fks = {row[2]: row for row in _foreign_keys(db_path, BINDINGS)}
    assert binding_fks["organizations"][6] == "CASCADE"
    assert binding_fks[CONFIGS][6] == "CASCADE"
    assert binding_fks["users"][6] == "SET NULL"
    event_fks = {row[2]: row for row in _foreign_keys(db_path, EVENTS)}
    assert event_fks[CONFIGS][6] == "CASCADE"

    # 唯一约束（SQLite autoindex origin='u'）与领取索引。
    config_index_rows = list(
        sqlite3.connect(str(db_path)).execute(f"PRAGMA index_list({CONFIGS})").fetchall()
    )
    assert any(row[2] == 1 and row[3] == "u" for row in config_index_rows)
    assert "ix_im_channel_configs_org_enabled" in _indexes(db_path, CONFIGS)
    assert "ix_im_channel_bindings_org" in _indexes(db_path, BINDINGS)
    assert "ix_im_inbound_events_status_next_attempt" in _indexes(db_path, EVENTS)
    assert "ix_im_inbound_events_status_processing" in _indexes(db_path, EVENTS)

    channel_id = _insert_channel(db_path)
    _insert_binding(db_path, channel_id)
    _insert_event(db_path, channel_id)
    # 同组织 provider+name 唯一。
    try:
        _exec(
            db_path,
            f"INSERT INTO {CONFIGS} "
            "(id, organization_id, provider, name, app_secret_encrypted) "
            "VALUES ('c2', 1, 'feishu', 'feishu-main', 'cipher')",
        )
        raise AssertionError("同组织重复 provider+name 必须被唯一约束拒绝")
    except sqlite3.IntegrityError:
        pass
    # 同渠道 event_id 唯一（幂等最终仲裁）。
    try:
        _exec(
            db_path,
            f"INSERT INTO {EVENTS} "
            "(id, channel_id, organization_id, provider, event_id, status) "
            "VALUES ('e2', 'c1', 1, 'feishu', 'evt1', 'received')",
        )
        raise AssertionError("同渠道重复 event_id 必须被唯一约束拒绝")
    except sqlite3.IntegrityError:
        pass

    # 用户删除 → 绑定映射 SET NULL；渠道删除 → 绑定/事件级联清理。
    _exec(db_path, "DELETE FROM users WHERE id = 3")
    assert _scalar(db_path, "SELECT docmind_user_id FROM im_channel_bindings WHERE id='b1'") is None
    _exec(db_path, "DELETE FROM im_channel_configs WHERE id='c1'")
    assert _scalar(db_path, "SELECT COUNT(*) FROM im_channel_bindings") == 0
    assert _scalar(db_path, "SELECT COUNT(*) FROM im_inbound_events") == 0

    command.downgrade(cfg, PREV_REV)
    tables = _tables(db_path)
    assert not ({CONFIGS, BINDINGS, EVENTS} & tables)
    # 其它表与存量组织原样保留。
    assert _scalar(db_path, "SELECT COUNT(*) FROM organizations") == 1

    # 幂等：重复 downgrade / upgrade 不报错。
    command.downgrade(cfg, PREV_REV)
    command.upgrade(cfg, NEW_REV)
    command.upgrade(cfg, NEW_REV)
    assert _column_names(db_path, CONFIGS) == CONFIG_COLUMNS


def test_im_models_define_expected_tables():
    """模型层与迁移列集合一致（防漂移）。"""
    import app.models  # noqa: F401
    from app.core.database import Base

    assert {CONFIGS, BINDINGS, EVENTS} <= set(Base.metadata.tables)
    assert set(Base.metadata.tables[CONFIGS].columns.keys()) == CONFIG_COLUMNS
    assert set(Base.metadata.tables[BINDINGS].columns.keys()) == BINDING_COLUMNS
    assert set(Base.metadata.tables[EVENTS].columns.keys()) == EVENT_COLUMNS

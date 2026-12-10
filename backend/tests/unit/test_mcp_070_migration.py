"""迁移 070（出站 MCP 三表）单头/幂等/往返测试。

覆盖：单 head 与链条位置、revision 长度 <=32；三表列/唯一约束/索引；
NULL 作用域唯一性（全局与组织可同名；全局重复拒绝）；组织/用户删除的
外键语义（config 级联、enablement 级联、审计 SET NULL）；半应用幂等；
downgrade 只删本迁移创建的三张表且保留其它表与数据。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory

from alembic import command

BACKEND_ROOT = Path(__file__).resolve().parents[2]
PREV_REV = "069_graph_rag"
NEW_REV = "070_mcp_lifecycle"
CONFIGS = "mcp_server_configs"
ENABLEMENTS = "mcp_org_enablements"
AUDIT = "mcp_outbound_audit"
META = "mcp_config_meta"

CONFIG_COLUMNS = {
    "id",
    "organization_id",
    "scope_key",
    "name",
    "transport",
    "url",
    "command",
    "args",
    "cwd",
    "headers_encrypted",
    "env_encrypted",
    "description",
    "enabled",
    "allow_private_network",
    "verify_tls",
    "timeout",
    "rate_limit",
    "created_by",
    "created_at",
    "updated_at",
}
ENABLEMENT_COLUMNS = {
    "id",
    "organization_id",
    "server_id",
    "enabled",
    "tool_allowlist",
    "updated_by",
    "updated_at",
}
AUDIT_COLUMNS = {
    "id",
    "organization_id",
    "server_id",
    "server_name",
    "tool_name",
    "status",
    "latency_ms",
    "error_code",
    "created_at",
}
META_COLUMNS = {"key", "value", "updated_at"}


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
        # table_xinfo 才包含 generated column（table_info 会隐藏）。
        return conn.execute(f"PRAGMA table_xinfo({table})").fetchall()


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


def _insert_config(
    db_path: Path, *, org_id: int | None = None, name: str = "srv", created_by: int = 3
) -> int:
    _exec(
        db_path,
        f"INSERT INTO {CONFIGS} "
        "(organization_id, name, transport, url, enabled, created_by) "
        "VALUES (?, ?, 'http', 'https://example.com/mcp', 1, ?)",
        (org_id, name, created_by),
    )
    return int(
        _scalar(
            db_path,
            f"SELECT id FROM {CONFIGS} WHERE name = ? AND "
            + ("organization_id IS NULL" if org_id is None else "organization_id = ?"),
            (name,) if org_id is None else (name, org_id),
        )
    )


def test_migration_070_single_head_and_round_trip(tmp_path, monkeypatch):
    from app.core.config import settings

    db_path = tmp_path / "mig_mcp_070.db"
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
    assert ENABLEMENTS not in _tables(db_path)
    assert AUDIT not in _tables(db_path)
    assert META not in _tables(db_path)

    _seed_org_user(db_path)
    command.upgrade(cfg, NEW_REV)

    tables = _tables(db_path)
    assert CONFIGS in tables and ENABLEMENTS in tables and AUDIT in tables
    assert _column_names(db_path, CONFIGS) == CONFIG_COLUMNS
    assert _column_names(db_path, ENABLEMENTS) == ENABLEMENT_COLUMNS
    assert _column_names(db_path, AUDIT) == AUDIT_COLUMNS
    assert META in tables and _column_names(db_path, META) == META_COLUMNS
    assert _column_info(db_path, META, "key")[5] == 1

    # scope_key 是 VIRTUAL 生成列（MySQL 下 STORED 会让 organization_id 的
    # ON DELETE CASCADE 外键创建失败，错误 1215）。
    assert _column_info(db_path, CONFIGS, "scope_key")[6] in (2, 3)
    with sqlite3.connect(str(db_path)) as conn:
        ddl = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (CONFIGS,)
        ).fetchone()[0]
    assert "VIRTUAL" in ddl.upper(), "scope_key 必须是 VIRTUAL 生成列（MySQL FK CASCADE）"
    assert _column_info(db_path, CONFIGS, "organization_id")[3] == 0
    assert _column_info(db_path, CONFIGS, "enabled")[4] == "0"
    assert _column_info(db_path, CONFIGS, "verify_tls")[4] in ("1", "'1'")
    assert _column_info(db_path, CONFIGS, "rate_limit")[4] in ("10", "'10'")

    # 外键语义：config.org/created_by；enablement 双级联；审计 SET NULL。
    config_fks = {row[2]: row for row in _foreign_keys(db_path, CONFIGS)}
    assert config_fks["organizations"][6] == "CASCADE"
    assert config_fks["users"][6] == "SET NULL"
    enablement_fks = {row[2]: row for row in _foreign_keys(db_path, ENABLEMENTS)}
    assert enablement_fks["organizations"][6] == "CASCADE"
    assert enablement_fks[CONFIGS][6] == "CASCADE"
    assert enablement_fks["users"][6] == "SET NULL"
    audit_fks = {row[2]: row for row in _foreign_keys(db_path, AUDIT)}
    assert audit_fks[CONFIGS][6] == "SET NULL"

    assert "ix_mcp_server_configs_org_enabled" in _indexes(db_path, CONFIGS)
    assert "ix_mcp_org_enablements_server" in _indexes(db_path, ENABLEMENTS)
    assert "ix_mcp_outbound_audit_org_created" in _indexes(db_path, AUDIT)
    assert "ix_mcp_outbound_audit_server_created" in _indexes(db_path, AUDIT)

    # NULL 安全的唯一性：全局 "srv" 与组织 1 "srv" 可共存；同类重复拒绝。
    global_id = _insert_config(db_path, org_id=None, name="srv")
    org_id = _insert_config(db_path, org_id=1, name="srv")
    try:
        _insert_config(db_path, org_id=None, name="srv")
        raise AssertionError("重复全局 server 名必须被唯一约束拒绝")
    except sqlite3.IntegrityError:
        pass
    try:
        _insert_config(db_path, org_id=1, name="srv")
        raise AssertionError("同组织重复 server 名必须被唯一约束拒绝")
    except sqlite3.IntegrityError:
        pass

    _exec(
        db_path,
        f"INSERT INTO {ENABLEMENTS} (organization_id, server_id, enabled, tool_allowlist) "
        "VALUES (1, ?, 1, '[\"echo\"]')",
        (global_id,),
    )
    try:
        _exec(
            db_path,
            f"INSERT INTO {ENABLEMENTS} (organization_id, server_id, enabled) VALUES (1, ?, 1)",
            (global_id,),
        )
        raise AssertionError("同组织同 server 的 enablement 必须唯一")
    except sqlite3.IntegrityError:
        pass

    _exec(
        db_path,
        f"INSERT INTO {AUDIT} (organization_id, server_id, server_name, tool_name, status, latency_ms) "
        "VALUES (1, ?, 'srv', 'echo', 'success', 3)",
        (org_id,),
    )
    audit_id = int(_scalar(db_path, f"SELECT MAX(id) FROM {AUDIT}"))

    # 创建者删除 → created_by 置 NULL；审计 server 删除 → server_id SET NULL。
    _exec(db_path, "DELETE FROM users WHERE id = 3")
    assert _scalar(db_path, f"SELECT created_by FROM {CONFIGS} WHERE id = ?", (global_id,)) is None
    _exec(db_path, f"DELETE FROM {CONFIGS} WHERE id = ?", (org_id,))
    assert _scalar(db_path, f"SELECT server_id FROM {AUDIT} WHERE id = ?", (audit_id,)) is None
    assert _scalar(db_path, f"SELECT COUNT(*) FROM {AUDIT}") == 1

    # 组织删除 → config + enablement 级联清理。
    _exec(db_path, "DELETE FROM organizations WHERE id = 1")
    assert _scalar(db_path, f"SELECT COUNT(*) FROM {CONFIGS}") == 1
    assert _scalar(db_path, f"SELECT COUNT(*) FROM {ENABLEMENTS}") == 0

    command.downgrade(cfg, PREV_REV)
    tables = _tables(db_path)
    assert CONFIGS not in tables and ENABLEMENTS not in tables and AUDIT not in tables
    assert META not in tables
    # 其它表与存量数据原样保留。
    assert _scalar(db_path, "SELECT COUNT(*) FROM organizations") == 1
    assert _scalar(db_path, "SELECT COUNT(*) FROM users") == 2

    # 幂等：重复 downgrade / upgrade 不报错。
    command.downgrade(cfg, PREV_REV)
    command.upgrade(cfg, NEW_REV)
    command.upgrade(cfg, NEW_REV)

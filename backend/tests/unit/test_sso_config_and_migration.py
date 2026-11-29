"""SSO 配置 fail-closed、URL/return_to 安全与 051 迁移往返测试（批次十九）。"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from cryptography.fernet import Fernet

from alembic import command
from app.core.config.loader import validate_sso_runtime
from app.core.config.schema import ConfigError
from app.core.outbound_url import OutboundUrlError, normalize_issuer, parse_outbound_url
from app.services import sso_service

BACKEND_ROOT = Path(__file__).resolve().parents[2]
PREV_REV = "050_public_kb_chat"
NEW_REV = "051_organization_sso"
SSO_TABLES = {
    "organization_sso_configs",
    "organization_sso_domains",
    "user_sso_identities",
}


def _settings(**overrides) -> SimpleNamespace:
    values = {
        "SSO_ENABLED": True,
        "SSO_ENCRYPTION_KEY": Fernet.generate_key().decode(),
        "PUBLIC_BASE_URL": "https://docmind.example.com",
        "FRONTEND_URL": "https://docmind.example.com",
        "SSO_ALLOWED_ISSUERS": "",
        "SSO_ALLOW_LOCALHOST": False,
        "JWT_SECRET_KEY": "jwt-secret",
        "SECRET_KEY": "app-secret",
        "WEBHOOK_ENCRYPTION_KEY": "",
    }
    values.update(overrides)
    return SimpleNamespace(**values)


# ── 配置 fail-closed ────────────────────────────────────────────────


def test_disabled_sso_needs_no_configuration():
    validate_sso_runtime(
        SimpleNamespace(
            SSO_ENABLED=False,
            SSO_ENCRYPTION_KEY="",
            PUBLIC_BASE_URL="",
            FRONTEND_URL="",
            SSO_ALLOWED_ISSUERS="",
        )
    )


@pytest.mark.parametrize(
    ("overrides", "field"),
    [
        ({"SSO_ENCRYPTION_KEY": ""}, "settings.SSO_ENCRYPTION_KEY"),
        ({"SSO_ENCRYPTION_KEY": "not-a-fernet-key"}, "settings.SSO_ENCRYPTION_KEY"),
        ({"PUBLIC_BASE_URL": ""}, "settings.PUBLIC_BASE_URL"),
        ({"FRONTEND_URL": ""}, "settings.FRONTEND_URL"),
        ({"PUBLIC_BASE_URL": "http://docmind.example.com"}, "settings.PUBLIC_BASE_URL"),
        ({"FRONTEND_URL": "https://user:pass@docmind.example.com"}, "settings.FRONTEND_URL"),
        ({"SSO_ALLOWED_ISSUERS": "http://idp.example.com"}, "settings.SSO_ALLOWED_ISSUERS"),
    ],
)
def test_enabled_sso_fails_closed(overrides, field):
    with pytest.raises(ConfigError) as exc:
        validate_sso_runtime(_settings(**overrides))
    assert exc.value.path == field


def test_localhost_http_allowed_only_with_explicit_test_switch():
    """默认严格 HTTPS；localhost http 必须显式打开测试开关。"""
    with pytest.raises(ConfigError) as exc:
        validate_sso_runtime(
            _settings(
                PUBLIC_BASE_URL="http://localhost:8000",
                FRONTEND_URL="http://localhost:5173",
            )
        )
    assert exc.value.path == "settings.PUBLIC_BASE_URL"

    validate_sso_runtime(
        _settings(
            PUBLIC_BASE_URL="http://localhost:8000",
            FRONTEND_URL="http://localhost:5173",
            SSO_ALLOW_LOCALHOST=True,
        )
    )


def test_sso_key_must_differ_from_other_secrets():
    key = Fernet.generate_key().decode()
    for field in ("JWT_SECRET_KEY", "SECRET_KEY", "WEBHOOK_ENCRYPTION_KEY"):
        with pytest.raises(ConfigError) as exc:
            validate_sso_runtime(_settings(SSO_ENCRYPTION_KEY=key, **{field: key}))
        assert exc.value.path == "settings.SSO_ENCRYPTION_KEY"


def test_valid_allowlist_accepted():
    validate_sso_runtime(
        _settings(SSO_ALLOWED_ISSUERS="https://idp.example.com,https://login.example.org/tenant")
    )


# ── 出站 URL / return_to ────────────────────────────────────────────


@pytest.mark.parametrize(
    "url",
    [
        "http://idp.example.com",
        "http://localhost",
        "https://localhost",
        "https://127.0.0.1",
        "https://10.0.0.5",
        "https://169.254.169.254",
        "https://[::1]",
        "https://[64:ff9b::127.0.0.1]",
        "https://[64:ff9b::8.8.8.8]",
        "https://[::ffff:127.0.0.1]",
        "https://user:pass@idp.example.com",
        "https://idp.example.com/path?x=1",
        "https://idp.example.com/path#frag",
        "ftp://idp.example.com",
    ],
)
def test_outbound_url_rejects_unsafe_values(url):
    with pytest.raises(OutboundUrlError):
        parse_outbound_url(url)


def test_outbound_url_localhost_only_with_test_switch():
    parsed = parse_outbound_url("http://localhost:8000", allow_localhost_http=True)
    assert parsed.host == "localhost"
    with pytest.raises(OutboundUrlError):
        parse_outbound_url("http://127.0.0.1:8000")


@pytest.mark.parametrize(
    "address",
    [
        "64:ff9b::127.0.0.1",
        "64:ff9b::10.0.0.1",
        "64:ff9b::8.8.8.8",
        "64:ff9b:1::1",
        "::ffff:127.0.0.1",
        "::ffff:169.254.169.254",
    ],
)
def test_nat64_and_mapped_ipv4_rejected(address):
    from app.core.outbound_url import is_disallowed_ip

    assert is_disallowed_ip(address) is True


def test_normalize_issuer_keeps_path_and_strips_slash():
    assert normalize_issuer("https://idp.example.com/") == "https://idp.example.com"
    assert (
        normalize_issuer("https://login.example.com/tenant/v2.0/")
        == "https://login.example.com/tenant/v2.0"
    )


def test_return_to_whitelist(monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "FRONTEND_URL", "https://docmind.example.com")
    assert sso_service.sanitize_return_to(None) is None
    assert sso_service.sanitize_return_to("/dashboard") == "/dashboard"
    assert sso_service.sanitize_return_to("/a?b=1#c") == "/a?b=1#c"
    assert (
        sso_service.sanitize_return_to("https://docmind.example.com/dashboard?tab=1")
        == "/dashboard?tab=1"
    )
    for bad in [
        "https://evil.example.com/",
        "//evil.example.com",
        "\\\\evil.example.com",
        "/%2f%2fevil.example.com",
        "javascript:alert(1)",
        "https://docmind.example.com.evil.com/",
    ]:
        with pytest.raises(sso_service.SsoValidationError):
            sso_service.sanitize_return_to(bad)


def test_role_mapping_parse_ignores_unknown_target_roles():
    """M04：parse 层未知角色值一律忽略；不得被解释成 org_admin。"""
    from app.models.sso import OrganizationSsoConfig

    raw = (
        '{"admins":"superuser","owners":"owner","case":"OrgAdmin",'
        '"staff":"user","lead":"org_admin"}'
    )
    assert sso_service.parse_group_role_mapping(raw) == {
        "staff": "user",
        "lead": "org_admin",
    }
    config = OrganizationSsoConfig(
        organization_id=1,
        issuer="https://idp.example.com",
        client_id="c",
        secret_ciphertext="cipher",
        group_role_mapping=raw,
    )
    # 命中未知值（或大小写变体）按未命中处理：显式降为 user，绝不是 org_admin。
    assert sso_service.resolve_mapped_role(config, {"groups": ["admins"]}) == "user"
    assert sso_service.resolve_mapped_role(config, {"groups": ["owners", "case"]}) == "user"
    assert sso_service.resolve_mapped_role(config, {"groups": ["lead"]}) == "org_admin"

    # 全部值未知 = 空映射（保持批次十九行为，不写角色）。
    only_unknown = '{"admins":"superuser","owners":"owner"}'
    assert sso_service.parse_group_role_mapping(only_unknown) == {}
    unknown_config = OrganizationSsoConfig(
        organization_id=1,
        issuer="https://idp.example.com",
        client_id="c",
        secret_ciphertext="cipher",
        group_role_mapping=only_unknown,
    )
    assert sso_service.resolve_mapped_role(unknown_config, {"groups": ["admins"]}) is None

    # 损坏 JSON / 非字符串值按空处理，绝不抛出到登录路径。
    assert sso_service.parse_group_role_mapping("not-json") == {}
    assert sso_service.parse_group_role_mapping('{"admins": 1}') == {}
    assert sso_service.parse_group_role_mapping('["org_admin"]') == {}


# ── 迁移 051：单头 / 幂等 / 双向往返 ────────────────────────────────


def _cfg() -> Config:
    cfg = Config(str(BACKEND_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND_ROOT / "alembic"))
    return cfg


def _exec(db_path: Path, sql: str, params: tuple = ()) -> None:
    with sqlite3.connect(str(db_path)) as conn:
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


def _foreign_keys(db_path: Path, table: str) -> dict[str, dict]:
    with sqlite3.connect(str(db_path)) as conn:
        rows = conn.execute(f"PRAGMA foreign_key_list({table})").fetchall()
    return {
        row[3]: {"table": row[2], "to": row[4], "on_delete": (row[6] or "").upper()} for row in rows
    }


def test_migration_051_single_head_and_round_trip(tmp_path, monkeypatch):
    from app.core.config import settings

    db_path = tmp_path / "mig_sso.db"
    monkeypatch.setattr(settings, "DATABASE_URL", f"sqlite+aiosqlite:///{db_path.as_posix()}")
    cfg = _cfg()

    script = ScriptDirectory.from_config(cfg)
    heads = script.get_heads()
    assert len(heads) == 1, f"迁移必须单头，实际 {heads}"
    chain = [rev.revision for rev in script.iterate_revisions(NEW_REV, "base")]
    assert chain.index(PREV_REV) == chain.index(NEW_REV) + 1
    assert len(NEW_REV) <= 32, "revision id 必须 <= 32（MySQL version_num VARCHAR(32)）"

    command.upgrade(cfg, PREV_REV)
    assert not (SSO_TABLES & _table_names(db_path))

    command.upgrade(cfg, NEW_REV)
    tables = _table_names(db_path)
    assert tables >= SSO_TABLES
    assert _columns(db_path, "organization_sso_configs") >= {
        "id",
        "organization_id",
        "issuer",
        "client_id",
        "secret_ciphertext",
        "enabled",
        "created_at",
        "updated_at",
    }
    assert _columns(db_path, "organization_sso_domains") >= {
        "id",
        "config_id",
        "domain",
        "created_at",
    }
    assert _columns(db_path, "user_sso_identities") >= {
        "id",
        "config_id",
        "issuer",
        "user_id",
        "subject",
        "created_at",
    }
    assert ("organization_id",) in _unique_index_columns(db_path, "organization_sso_configs")
    assert ("domain",) in _unique_index_columns(db_path, "organization_sso_domains")
    assert ("config_id", "issuer", "subject") in _unique_index_columns(
        db_path, "user_sso_identities"
    )

    fks = _foreign_keys(db_path, "organization_sso_configs")
    assert fks["organization_id"]["table"] == "organizations"
    assert fks["organization_id"]["on_delete"] == "CASCADE"
    assert _foreign_keys(db_path, "organization_sso_domains")["config_id"]["on_delete"] == "CASCADE"
    identity_fks = _foreign_keys(db_path, "user_sso_identities")
    assert identity_fks["config_id"]["on_delete"] == "CASCADE"
    assert identity_fks["user_id"]["on_delete"] == "CASCADE"

    # 存量数据：插入组织/用户/配置/域名/身份，downgrade 只删 SSO 表。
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
        "INSERT INTO organization_sso_configs "
        "(id, organization_id, issuer, client_id, secret_ciphertext, enabled) "
        "VALUES (1, 1, 'https://idp.example.com', 'c', 'cipher', 1)",
    )
    _exec(
        db_path,
        "INSERT INTO organization_sso_domains (id, config_id, domain) VALUES (1, 1, 'example.com')",
    )
    _exec(
        db_path,
        "INSERT INTO user_sso_identities (id, config_id, issuer, user_id, subject) "
        "VALUES (1, 1, 'https://idp.example.com', 1, 'sub')",
    )

    command.downgrade(cfg, PREV_REV)
    tables = _table_names(db_path)
    assert not (SSO_TABLES & tables)
    assert "users" in tables and "organizations" in tables
    assert _scalar(db_path, "SELECT COUNT(*) FROM users") == 1
    assert _scalar(db_path, "SELECT COUNT(*) FROM organizations") == 1

    command.upgrade(cfg, NEW_REV)
    assert _table_names(db_path) >= SSO_TABLES
    assert _scalar(db_path, "SELECT COUNT(*) FROM organization_sso_configs") == 0

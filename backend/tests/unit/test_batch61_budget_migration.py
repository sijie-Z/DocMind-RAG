"""批次六十一迁移 076：组织预算告警（单头、加列/建表/索引、双向往返）。

验收：
- 迁移链单头，076 直接接在 075 之后，revision id <= 32；
- 升级：organization_settings 新增 4 列（成本配额 / 阈值 / 开关 / 接收人）、
  budget_alerts 表 + 唯一去重键 (org, period, threshold, kind) + org 索引、
  token_usage_records 复合索引；既有设置行原样保留且新列为 NULL；
- 降级：只回收本迁移新增对象，存量组织/设置行保留；可再次升级（可重放）。
"""

import sqlite3
from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory

from alembic import command

BACKEND_ROOT = Path(__file__).resolve().parents[2]
PREV_REV = "075_skill_drafts_scripts"
NEW_REV = "076_org_budget_alerts"
NEW_SETTINGS_COLUMNS = {
    "monthly_cost_quota_usd",
    "budget_warning_thresholds",
    "budget_alert_enabled",
    "budget_alert_recipients",
}
ALERT_COLUMNS = {
    "id",
    "organization_id",
    "period",
    "threshold",
    "kind",
    "status",
    "used_value",
    "quota_value",
    "created_at",
}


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


def _columns(db_path: Path, table: str) -> dict[str, dict]:
    with sqlite3.connect(str(db_path)) as conn:
        rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    # cid, name, type, notnull, dflt_value, pk
    return {
        r[1]: {"type": r[2], "notnull": bool(r[3]), "default": r[4], "pk": bool(r[5])} for r in rows
    }


def _table_names(db_path: Path) -> set[str]:
    with sqlite3.connect(str(db_path)) as conn:
        rows = conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    return {r[0] for r in rows}


def _indexes(db_path: Path, table: str) -> dict[str, tuple[str, ...]]:
    out: dict[str, tuple[str, ...]] = {}
    with sqlite3.connect(str(db_path)) as conn:
        indexes = conn.execute(f"PRAGMA index_list({table})").fetchall()
        for row in indexes:
            # seq, name, unique, origin, partial
            cols = conn.execute(f"PRAGMA index_info({row[1]})").fetchall()
            out[row[1]] = tuple(c[2] for c in cols)
    return out


def _insert_baseline(db_path: Path) -> None:
    _exec(
        db_path,
        "INSERT INTO organizations "
        "(id, name, color, is_private, level, sort_order, owner_id, created_at, updated_at) "
        "VALUES (1, 'org-a', '#000000', 0, 0, 0, 1, '2026-01-01 00:00:00', "
        "'2026-01-01 00:00:00')",
    )
    _exec(
        db_path,
        "INSERT INTO organization_settings (organization_id, monthly_token_quota) VALUES (1, 1000)",
    )


def test_batch61_migration_single_head_and_round_trip(tmp_path, monkeypatch):
    from app.core.config import settings

    db_path = tmp_path / "mig_batch61.db"
    monkeypatch.setattr(settings, "DATABASE_URL", f"sqlite+aiosqlite:///{db_path.as_posix()}")
    cfg = _cfg()

    # ── 1. 迁移链：单头 + 076 在 head 的祖先链上、直接接在 075 之后 ──
    # 不要求 076 是当前 head：后续批次新增迁移时本测试仍应通过。
    script = ScriptDirectory.from_config(cfg)
    heads = script.get_heads()
    assert len(heads) == 1, f"迁移必须单头，实际 {heads}"
    chain = [rev.revision for rev in script.iterate_revisions(heads[0], "base")]
    assert NEW_REV in chain, f"076 必须在当前 head 的祖先链上，实际链 {chain}"
    assert PREV_REV in chain, f"075 必须在当前 head 的祖先链上，实际链 {chain}"
    assert chain.index(PREV_REV) == chain.index(NEW_REV) + 1, (
        f"076 必须直接接在 {PREV_REV} 之后，实际链 {chain}"
    )
    assert len(NEW_REV) <= 32, "revision id 必须 <= 32（MySQL version_num VARCHAR(32)）"

    # ── 2. 升到旧 head：新对象都不存在 ──
    command.upgrade(cfg, PREV_REV)
    assert "budget_alerts" not in _table_names(db_path)
    assert NEW_SETTINGS_COLUMNS.isdisjoint(_columns(db_path, "organization_settings"))
    usage_indexes = _indexes(db_path, "token_usage_records")
    assert "ix_token_usage_records_org_created" not in usage_indexes

    # 旧 schema 下塞存量数据（升级窗口前的历史行必须原样保留）
    _insert_baseline(db_path)

    # ── 3. 升到 076：加列 + 建表 + 索引 ──
    command.upgrade(cfg, NEW_REV)
    settings_cols = _columns(db_path, "organization_settings")
    assert set(settings_cols) >= NEW_SETTINGS_COLUMNS, f"列不齐: {sorted(settings_cols)}"
    for name in NEW_SETTINGS_COLUMNS:
        assert settings_cols[name]["notnull"] is False, f"{name} 必须可空（NULL=未配置）"

    assert "budget_alerts" in _table_names(db_path)
    alert_cols = _columns(db_path, "budget_alerts")
    assert set(alert_cols) >= ALERT_COLUMNS, f"告警列不齐: {sorted(alert_cols)}"
    assert alert_cols["organization_id"]["notnull"] is True
    assert alert_cols["period"]["notnull"] is True
    assert alert_cols["threshold"]["notnull"] is True
    assert alert_cols["kind"]["notnull"] is True

    alert_indexes = _indexes(db_path, "budget_alerts")
    unique_sets = {
        tuple(cols)
        for name, cols in alert_indexes.items()
        if name.startswith("sqlite_autoindex_") or "dedupe" in name
    }
    assert ("organization_id", "period", "threshold", "kind") in unique_sets, (
        f"去重唯一键缺失，实际索引 {alert_indexes}"
    )
    assert "ix_budget_alerts_organization_id" in alert_indexes

    usage_indexes = _indexes(db_path, "token_usage_records")
    assert usage_indexes.get("ix_token_usage_records_org_created") == (
        "organization_id",
        "created_at",
    ), "月度组织聚合必须有 (organization_id, created_at) 复合索引"

    # 存量行保留、新列 NULL（不臆造配置）
    assert _scalar(db_path, "SELECT COUNT(*) FROM organization_settings") == 1
    assert _scalar(db_path, "SELECT monthly_token_quota FROM organization_settings") == 1000
    for name in NEW_SETTINGS_COLUMNS:
        assert _scalar(db_path, f"SELECT {name} FROM organization_settings") is None, (
            f"{name} 对存量行必须保持 NULL"
        )

    # 幂等：对已处于 076 的库再次 upgrade 不报错、不重复建对象。
    command.upgrade(cfg, NEW_REV)
    assert _scalar(db_path, "SELECT COUNT(*) FROM organization_settings") == 1

    # ── 4. 降级回 075：只删本迁移对象，存量行保留 ──
    command.downgrade(cfg, PREV_REV)
    assert "budget_alerts" not in _table_names(db_path)
    assert NEW_SETTINGS_COLUMNS.isdisjoint(_columns(db_path, "organization_settings"))
    assert "ix_token_usage_records_org_created" not in _indexes(db_path, "token_usage_records")
    assert _scalar(db_path, "SELECT COUNT(*) FROM organization_settings") == 1
    assert _scalar(db_path, "SELECT monthly_token_quota FROM organization_settings") == 1000

    # ── 5. 再升级（双向往返可重放） ──
    command.upgrade(cfg, NEW_REV)
    assert "budget_alerts" in _table_names(db_path)
    assert set(_columns(db_path, "organization_settings")) >= NEW_SETTINGS_COLUMNS
    assert "ix_token_usage_records_org_created" in _indexes(db_path, "token_usage_records")

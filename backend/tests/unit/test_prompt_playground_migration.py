"""批次六十三迁移 077：Prompt Playground（单头、三表、索引、双向往返）。

验收：
- 迁移链单头，077 直接接在 076 之后，revision id <= 32；
- 升级：prompt_experiments / prompt_variants / prompt_variant_runs 三表、
  唯一键 (experiment_id,name) 与 (variant_id,case_id)、列表/状态索引；
- 降级：只回收本迁移新增表，既有组织/模板行原样保留；可再次升级（可重放）。
"""

import sqlite3
from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory

from alembic import command

BACKEND_ROOT = Path(__file__).resolve().parents[2]
PREV_REV = "076_org_budget_alerts"
NEW_REV = "077_prompt_playground"

EXPERIMENT_COLUMNS = {
    "id",
    "organization_id",
    "name",
    "description",
    "dataset_json",
    "dataset_hash",
    "dataset_case_count",
    "status",
    "created_by",
    "created_at",
    "updated_at",
    "started_at",
    "completed_at",
    "archived_at",
    "archived_by",
    "run_owner",
    "run_token",
    "heartbeat_at",
}
VARIANT_COLUMNS = {
    "id",
    "experiment_id",
    "organization_id",
    "name",
    "prompt_text",
    "prompt_template_id",
    "prompt_template_version",
    "prompt_template_scope",
    "model",
    "params",
    "created_by",
    "created_at",
}
RUN_COLUMNS = {
    "id",
    "organization_id",
    "variant_id",
    "case_id",
    "case_index",
    "status",
    "answer",
    "citations",
    "latency_ms",
    "tokens_in",
    "tokens_out",
    "cost_usd",
    "score_json",
    "error_code",
    "created_at",
    "completed_at",
}
PROMOTION_COLUMNS = {
    "id",
    "organization_id",
    "experiment_id",
    "variant_id",
    "template_id",
    "version",
    "created_new_template",
    "created_by",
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
        "INSERT INTO prompt_templates "
        "(id, name, content, description, is_active, is_system, scope, organization_id, "
        "category, version, created_at) "
        "VALUES (1, '模板A', '旧内容', NULL, 1, 0, 'organization', 1, 'general', 1, "
        "'2026-01-01 00:00:00')",
    )


def test_batch63_migration_single_head_and_round_trip(tmp_path, monkeypatch):
    from app.core.config import settings

    db_path = tmp_path / "mig_batch63.db"
    monkeypatch.setattr(settings, "DATABASE_URL", f"sqlite+aiosqlite:///{db_path.as_posix()}")
    cfg = _cfg()

    # ── 1. 迁移链：单头 + 077 在 head 的祖先链上、直接接在 076 之后 ──
    # 不要求 077 是当前 head：后续批次新增迁移时本测试仍应通过。
    script = ScriptDirectory.from_config(cfg)
    heads = script.get_heads()
    assert len(heads) == 1, f"迁移必须单头，实际 {heads}"
    chain = [rev.revision for rev in script.iterate_revisions(heads[0], "base")]
    assert NEW_REV in chain, f"077 必须在当前 head 的祖先链上，实际链 {chain}"
    assert PREV_REV in chain, f"076 必须在当前 head 的祖先链上，实际链 {chain}"
    assert chain.index(PREV_REV) == chain.index(NEW_REV) + 1, (
        f"077 必须直接接在 {PREV_REV} 之后，实际链 {chain}"
    )
    assert len(NEW_REV) <= 32, "revision id 必须 <= 32（MySQL version_num VARCHAR(32)）"

    # ── 2. 升到旧 head：新表都不存在 ──
    command.upgrade(cfg, PREV_REV)
    assert {"prompt_experiments", "prompt_variants", "prompt_variant_runs"}.isdisjoint(
        _table_names(db_path)
    )
    _insert_baseline(db_path)

    # ── 3. 升到 077：三表 + 唯一键 + 索引 ──
    command.upgrade(cfg, NEW_REV)
    tables = _table_names(db_path)
    assert {
        "prompt_experiments",
        "prompt_variants",
        "prompt_variant_runs",
        "prompt_experiment_promotions",
    } <= tables
    assert set(_columns(db_path, "prompt_experiments")) >= EXPERIMENT_COLUMNS
    assert set(_columns(db_path, "prompt_variants")) >= VARIANT_COLUMNS
    assert set(_columns(db_path, "prompt_variant_runs")) >= RUN_COLUMNS
    assert set(_columns(db_path, "prompt_experiment_promotions")) >= PROMOTION_COLUMNS
    assert _columns(db_path, "prompt_experiments")["dataset_json"]["notnull"] is True
    assert _columns(db_path, "prompt_variants")["prompt_text"]["notnull"] is True
    assert _columns(db_path, "prompt_variant_runs")["case_id"]["notnull"] is True

    variant_indexes = _indexes(db_path, "prompt_variants")
    assert variant_indexes.get("ix_prompt_variants_experiment") == ("experiment_id",)
    unique_sets = {
        tuple(cols)
        for name, cols in variant_indexes.items()
        if name.startswith("sqlite_autoindex_") or "uq_" in name
    }
    assert ("experiment_id", "name") in unique_sets, f"变体唯一键缺失: {variant_indexes}"

    run_indexes = _indexes(db_path, "prompt_variant_runs")
    assert run_indexes.get("ix_prompt_variant_runs_variant_status") == (
        "variant_id",
        "status",
    )
    assert run_indexes.get("ix_prompt_variant_runs_org_created") == (
        "organization_id",
        "created_at",
    )
    run_unique_sets = {
        tuple(cols)
        for name, cols in run_indexes.items()
        if name.startswith("sqlite_autoindex_") or "uq_" in name
    }
    assert ("variant_id", "case_id") in run_unique_sets, f"运行唯一键缺失: {run_indexes}"

    promotion_indexes = _indexes(db_path, "prompt_experiment_promotions")
    promotion_unique_sets = {
        tuple(cols)
        for name, cols in promotion_indexes.items()
        if name.startswith("sqlite_autoindex_") or "uq_" in name
    }
    assert ("experiment_id", "variant_id") in promotion_unique_sets, (
        f"提升台账唯一键缺失: {promotion_indexes}"
    )
    assert "ix_prompt_experiment_promotions_org" in promotion_indexes

    experiment_indexes = _indexes(db_path, "prompt_experiments")
    assert experiment_indexes.get("ix_prompt_experiments_org_created") == (
        "organization_id",
        "created_at",
    )
    assert experiment_indexes.get("ix_prompt_experiments_org_status") == (
        "organization_id",
        "status",
    )

    # 存量行保留、新表不臆造数据
    assert _scalar(db_path, "SELECT COUNT(*) FROM prompt_templates") == 1
    assert _scalar(db_path, "SELECT content FROM prompt_templates") == "旧内容"
    assert _scalar(db_path, "SELECT COUNT(*) FROM prompt_experiments") == 0

    # 幂等：对已处于 077 的库再次 upgrade 不报错、不重复建对象。
    command.upgrade(cfg, NEW_REV)
    assert _scalar(db_path, "SELECT COUNT(*) FROM prompt_templates") == 1

    # ── 4. 降级回 076：只删本迁移对象，存量行保留 ──
    command.downgrade(cfg, PREV_REV)
    assert {
        "prompt_experiments",
        "prompt_variants",
        "prompt_variant_runs",
        "prompt_experiment_promotions",
    }.isdisjoint(_table_names(db_path))
    assert _scalar(db_path, "SELECT COUNT(*) FROM prompt_templates") == 1
    assert _scalar(db_path, "SELECT content FROM prompt_templates") == "旧内容"

    # ── 5. 再升级（双向往返可重放） ──
    command.upgrade(cfg, NEW_REV)
    assert {
        "prompt_experiments",
        "prompt_variants",
        "prompt_variant_runs",
        "prompt_experiment_promotions",
    } <= _table_names(db_path)
    assert "ix_prompt_variant_runs_variant_status" in _indexes(db_path, "prompt_variant_runs")

"""迁移 087（批次八十三）：在线评测闭环列/告警表。

覆盖：单 head 086→087；旧样本/旧采样设定行保留；新增列/索引/唯一约束实际生效
（同一 org 的 run_ref 唯一、NULL run_ref 可多行、告警 dedupe_key 唯一）；重复
upgrade/downgrade 幂等；ORM create_all 与迁移产物列/可空性/类型一致。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import sqlalchemy as sa
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, inspect

import app.models  # noqa: F401 — 填充 Base.metadata
from alembic import command
from app.core.config import settings
from app.core.database import Base

BACKEND_ROOT = Path(__file__).resolve().parents[2]
PREV_REV = "086_identity_reliability"
NEW_REV = "087_eval_online_loop"
SAMPLES = "eval_online_samples"
SETTINGS = "eval_sampling_settings"
ALERTS = "eval_regression_alerts"
USAGE = "token_usage_records"

SAMPLE_NEW_COLUMNS = {
    "run_ref",
    "judged_score",
    "score_json",
    "judge_status",
    "judge_annotator",
    "judge_model",
    "judge_cost_usd",
    "judge_error",
    "judged_at",
}
SETTINGS_NEW_COLUMNS = {
    "regression_alert_enabled",
    "regression_metric",
    "regression_threshold",
    "regression_min_samples",
    "regression_window_hours",
    "regression_baseline_hours",
}
SAMPLE_INDEXES = {
    "uq_eval_online_samples_org_run_ref",
    "ix_eval_online_samples_org_source_captured",
    "ix_eval_online_samples_org_judge_status",
}
ALERT_COLUMNS = {
    "id",
    "organization_id",
    "metric",
    "source",
    "dataset_id",
    "window_start",
    "window_end",
    "baseline_start",
    "baseline_end",
    "current_value",
    "baseline_value",
    "drop_ratio",
    "threshold",
    "sample_count",
    "baseline_count",
    "dedupe_key",
    "status",
    "created_at",
}


def _cfg() -> Config:
    cfg = Config(str(BACKEND_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND_ROOT / "alembic"))
    return cfg


def _tables(db_path: Path) -> set[str]:
    with sqlite3.connect(str(db_path)) as conn:
        return {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def _columns(db_path: Path, table: str) -> dict[str, tuple[str, int]]:
    with sqlite3.connect(str(db_path)) as conn:
        rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    return {row[1]: (str(row[2]).upper(), int(row[3])) for row in rows}


def _index_names(db_path: Path, table: str) -> set[str]:
    with sqlite3.connect(str(db_path)) as conn:
        return {row[1] for row in conn.execute(f"PRAGMA index_list({table})").fetchall()}


def _seed_legacy(db_path: Path) -> None:
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            "INSERT INTO users "
            "(id, username, email, hashed_password, role, is_active, is_superuser, "
            "created_at, updated_at) "
            "VALUES (7, 'u7', 'u7@example.com', 'x', 'admin', 1, 0, "
            "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
        )
        conn.execute(
            "INSERT INTO organizations "
            "(id, name, color, is_private, level, sort_order, owner_id, "
            "created_at, updated_at) "
            "VALUES (1, 'Org87', '#000000', 0, 0, 0, 7, "
            "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
        )
        conn.execute(
            "INSERT INTO eval_online_samples "
            "(id, organization_id, source, source_ref, sample_rate, payload_hash, "
            "payload_json, redaction_count, status, captured_at, created_at) "
            "VALUES (8701, 1, 'chat', 'legacy-1', 1.0, 'legacy-hash', "
            "'{\"input\": \"legacy\"}', 0, 'pending', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
        )
        conn.execute(
            "INSERT INTO eval_sampling_settings "
            "(id, organization_id, enabled, sample_rate, max_per_day, retention_days, "
            "source, created_at, updated_at) "
            "VALUES (8711, 1, 1, 0.5, 100, 30, 'any', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
        )
        conn.commit()


def _assert_upgraded(db_path: Path) -> None:
    assert _tables(db_path) >= {ALERTS}
    sample_cols = _columns(db_path, SAMPLES)
    assert set(sample_cols) >= SAMPLE_NEW_COLUMNS
    assert all(sample_cols[name][1] == 0 for name in SAMPLE_NEW_COLUMNS)
    settings_cols = _columns(db_path, SETTINGS)
    assert set(settings_cols) >= SETTINGS_NEW_COLUMNS
    assert _index_names(db_path, SAMPLES) >= SAMPLE_INDEXES
    assert "ix_eval_regression_alerts_org_created" in _index_names(db_path, ALERTS)
    assert set(_columns(db_path, ALERTS)) == ALERT_COLUMNS
    # 系统级用量可无用户：token_usage_records.user_id 可空（NULL=仅组织归属）。
    assert _columns(db_path, USAGE)["user_id"][1] == 0

    with sqlite3.connect(str(db_path)) as conn:
        legacy = conn.execute(
            "SELECT id, run_ref, judged_score, judge_status FROM eval_online_samples WHERE id=8701"
        ).fetchone()
        assert legacy == (8701, None, None, None)
        assert conn.execute(
            "SELECT regression_alert_enabled FROM eval_sampling_settings WHERE id=8711"
        ).fetchone() == (None,)
        # NULL run_ref 可多行（兼容 admin 采样）。
        conn.execute(
            "INSERT INTO eval_online_samples "
            "(id, organization_id, source, sample_rate, payload_hash, redaction_count, "
            "status, captured_at, created_at) "
            "VALUES (8702, 1, 'run', 1.0, 'h2', 0, 'pending', "
            "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
        )
        # 同一 org 相同 run_ref 必须被唯一约束拒绝。
        conn.execute(
            "INSERT INTO eval_online_samples "
            "(id, organization_id, source, run_ref, sample_rate, payload_hash, "
            "redaction_count, status, captured_at, created_at) "
            "VALUES (8703, 1, 'chat', 'chat:m1', 1.0, 'h3', 0, 'pending', "
            "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
        )
        try:
            conn.execute(
                "INSERT INTO eval_online_samples "
                "(id, organization_id, source, run_ref, sample_rate, payload_hash, "
                "redaction_count, status, captured_at, created_at) "
                "VALUES (8704, 1, 'chat', 'chat:m1', 1.0, 'h4', 0, 'pending', "
                "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
            )
        except sqlite3.IntegrityError:
            pass
        else:  # pragma: no cover
            raise AssertionError("uq_eval_online_samples_org_run_ref 未生效")
        # 不同 org 相同 run_ref 允许。
        conn.execute(
            "INSERT INTO eval_online_samples "
            "(id, organization_id, source, run_ref, sample_rate, payload_hash, "
            "redaction_count, status, captured_at, created_at) "
            "VALUES (8705, 2, 'chat', 'chat:m1', 1.0, 'h5', 0, 'pending', "
            "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
        )
        # 告警 dedupe_key 唯一。
        alert_sql = (
            "INSERT INTO eval_regression_alerts "
            "(organization_id, metric, window_start, window_end, baseline_start, "
            "baseline_end, threshold, sample_count, baseline_count, dedupe_key, "
            "status, created_at) "
            "VALUES (1, 'auto_score', '2026-01-01 00:00:00', '2026-01-02 00:00:00', "
            "'2025-12-25 00:00:00', '2026-01-01 00:00:00', 0.1, 5, 5, 'dk-1', "
            "'created', CURRENT_TIMESTAMP)"
        )
        conn.execute(alert_sql)
        try:
            conn.execute(alert_sql)
        except sqlite3.IntegrityError:
            pass
        else:  # pragma: no cover
            raise AssertionError("uq_eval_regression_alerts_org_dedupe 未生效")
        # user_id=NULL 的系统/组织归属用量可写入。
        conn.execute(
            "INSERT INTO token_usage_records "
            "(user_id, organization_id, model, source, input_tokens, output_tokens, "
            "cost_usd, created_at) "
            "VALUES (NULL, 1, 'judge-model', 'eval_online_judge', 10, 5, 0.001, "
            "CURRENT_TIMESTAMP)"
        )
        assert conn.execute(
            "SELECT COUNT(*) FROM token_usage_records WHERE user_id IS NULL"
        ).fetchone() == (1,)
        conn.rollback()


def _assert_downgraded(db_path: Path) -> None:
    assert ALERTS not in _tables(db_path)
    assert not (SAMPLE_NEW_COLUMNS & set(_columns(db_path, SAMPLES)))
    assert not (SETTINGS_NEW_COLUMNS & set(_columns(db_path, SETTINGS)))
    assert not (SAMPLE_INDEXES & _index_names(db_path, SAMPLES))
    # 无 NULL 归属行时 downgrade 恢复 NOT NULL（数据安全可逆）。
    assert _columns(db_path, USAGE)["user_id"][1] == 1
    with sqlite3.connect(str(db_path)) as conn:
        assert conn.execute(
            "SELECT id, source FROM eval_online_samples WHERE id=8701"
        ).fetchone() == (8701, "chat")
        assert conn.execute(
            "SELECT enabled FROM eval_sampling_settings WHERE id=8711"
        ).fetchone() == (1,)


def test_migration_087_single_head_round_trip_and_uniqueness(tmp_path, monkeypatch):
    db_path = tmp_path / "batch83-migration.db"
    monkeypatch.setattr(settings, "DATABASE_URL", f"sqlite+aiosqlite:///{db_path.as_posix()}")
    cfg = _cfg()

    script = ScriptDirectory.from_config(cfg)
    heads = script.get_heads()
    assert len(heads) == 1, f"迁移必须单头，实际 {heads}"
    chain = [rev.revision for rev in script.iterate_revisions(heads[0], "base")]
    assert NEW_REV in chain and PREV_REV in chain
    assert chain.index(PREV_REV) == chain.index(NEW_REV) + 1, "087 必须紧接 086"
    assert len(NEW_REV) <= 32, "revision id 必须 <= 32"

    command.upgrade(cfg, PREV_REV)
    _seed_legacy(db_path)
    assert ALERTS not in _tables(db_path)
    assert not (SAMPLE_NEW_COLUMNS & set(_columns(db_path, SAMPLES)))

    command.upgrade(cfg, NEW_REV)
    _assert_upgraded(db_path)
    # 重复 upgrade 幂等。
    command.upgrade(cfg, NEW_REV)
    _assert_upgraded(db_path)

    command.downgrade(cfg, PREV_REV)
    _assert_downgraded(db_path)
    # 重复 downgrade 安全。
    command.downgrade(cfg, PREV_REV)

    command.upgrade(cfg, NEW_REV)
    _assert_upgraded(db_path)


def test_migration_087_orm_parity_with_models(tmp_path, monkeypatch):
    db_path = tmp_path / "batch83-parity.db"
    monkeypatch.setattr(settings, "DATABASE_URL", f"sqlite+aiosqlite:///{db_path.as_posix()}")
    command.upgrade(_cfg(), NEW_REV)

    migrated: dict[str, dict[str, dict]] = {}
    for table in (SAMPLES, SETTINGS, ALERTS):
        engine = create_engine(f"sqlite:///{db_path.as_posix()}")
        try:
            cols = inspect(engine).get_columns(table)
        finally:
            engine.dispose()
        migrated[table] = {col["name"]: col for col in cols}

    model_specs = {
        SAMPLES: (SAMPLE_NEW_COLUMNS, True),
        SETTINGS: (SETTINGS_NEW_COLUMNS, True),
        ALERTS: (ALERT_COLUMNS, False),
    }
    for table, (names, new_only) in model_specs.items():
        model_table = Base.metadata.tables[table]
        for name in names:
            assert name in migrated[table], f"迁移缺少 {table}.{name}"
            model_col = model_table.c[name]
            migrated_col = migrated[table][name]
            assert bool(migrated_col["nullable"]) == bool(model_col.nullable), (
                f"{table}.{name} 可空性与模型不一致"
            )
            assert str(migrated_col["type"]).upper() == str(model_col.type).upper(), (
                f"{table}.{name} 类型与模型不一致: {migrated_col['type']} vs {model_col.type}"
            )
        if new_only:
            # 模型上 083 列 + 087 列都必须存在（允许后续迁移继续扩展）。
            assert set(model_table.c.keys()) >= names

    usage_cols = migrated.get(USAGE)
    if usage_cols is None:
        engine = create_engine(f"sqlite:///{db_path.as_posix()}")
        try:
            usage_cols = {col["name"]: col for col in inspect(engine).get_columns(USAGE)}
        finally:
            engine.dispose()
    assert bool(usage_cols["user_id"]["nullable"]) is True
    assert bool(Base.metadata.tables[USAGE].c.user_id.nullable) is True
    assert (
        str(usage_cols["user_id"]["type"]).upper()
        == str(Base.metadata.tables[USAGE].c.user_id.type).upper()
    )

    sample_unique = {
        c.name
        for c in Base.metadata.tables[SAMPLES].constraints
        if isinstance(c, sa.UniqueConstraint)
    }
    assert "uq_eval_online_samples_org_run_ref" in sample_unique
    assert "uq_eval_online_samples_org_hash" in sample_unique
    alert_unique = {
        c.name
        for c in Base.metadata.tables[ALERTS].constraints
        if isinstance(c, sa.UniqueConstraint)
    }
    assert "uq_eval_regression_alerts_org_dedupe" in alert_unique
    assert "ix_eval_online_samples_org_source_captured" in {
        i.name for i in Base.metadata.tables[SAMPLES].indexes
    }
    assert "ix_eval_online_samples_org_judge_status" in {
        i.name for i in Base.metadata.tables[SAMPLES].indexes
    }

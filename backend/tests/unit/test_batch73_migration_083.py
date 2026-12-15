"""迁移 083（通用评测平台）。

覆盖：单头且紧接 082；七张新表结构（列/可空/类型）、索引、唯一约束；重复
upgrade 幂等；downgrade 只回收本迁移对象且保留存量数据；可再次升级；ORM
create_all 与 alembic 两条建库路径同形。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import sqlalchemy as sa
from alembic.config import Config
from alembic.script import ScriptDirectory

from alembic import command

BACKEND_ROOT = Path(__file__).resolve().parents[2]
PREV_REV = "082_workflow_triggers"
NEW_REV = "083_eval_platform"
DATASETS = "eval_datasets"
CASES = "eval_dataset_cases"
ANNOTATIONS = "eval_annotations"
SAMPLES = "eval_online_samples"
SAMPLING_SETTINGS = "eval_sampling_settings"
EXPERIMENTS = "eval_experiments"
EXPERIMENT_RUNS = "eval_experiment_runs"
NEW_TABLES = {
    DATASETS,
    CASES,
    ANNOTATIONS,
    SAMPLES,
    SAMPLING_SETTINGS,
    EXPERIMENTS,
    EXPERIMENT_RUNS,
}

DATASET_COLUMNS: dict[str, tuple[str, int]] = {
    "id": ("INTEGER", 1),
    "organization_id": ("INTEGER", 1),
    "name": ("VARCHAR(200)", 1),
    "description": ("TEXT", 0),
    "scope": ("VARCHAR(20)", 1),
    "owner_key": ("VARCHAR(40)", 1),
    "created_by": ("INTEGER", 1),
    "created_at": ("DATETIME", 1),
    "updated_at": ("DATETIME", 1),
}
CASE_COLUMNS: dict[str, tuple[str, int]] = {
    "id": ("INTEGER", 1),
    "dataset_id": ("INTEGER", 1),
    "case_key": ("VARCHAR(200)", 1),
    "input": ("TEXT", 1),
    "expected_output": ("TEXT", 0),
    "context_json": ("JSON", 0),
    "metadata_json": ("JSON", 0),
    "tags": ("JSON", 0),
    "source": ("VARCHAR(20)", 1),
    "created_at": ("DATETIME", 1),
}
ANNOTATION_COLUMNS: dict[str, tuple[str, int]] = {
    "id": ("INTEGER", 1),
    "organization_id": ("INTEGER", 1),
    "dataset_id": ("INTEGER", 1),
    "case_id": ("INTEGER", 1),
    "run_id": ("INTEGER", 0),
    "sample_id": ("INTEGER", 0),
    "annotator_id": ("INTEGER", 0),
    "label": ("VARCHAR(100)", 0),
    "score": ("INTEGER", 0),
    "notes": ("TEXT", 0),
    "status": ("VARCHAR(20)", 1),
    "claimed_at": ("DATETIME", 0),
    "completed_at": ("DATETIME", 0),
    "created_at": ("DATETIME", 1),
    "updated_at": ("DATETIME", 1),
}
SAMPLE_COLUMNS: dict[str, tuple[str, int]] = {
    "id": ("INTEGER", 1),
    "organization_id": ("INTEGER", 1),
    "source": ("VARCHAR(20)", 1),
    "source_ref": ("VARCHAR(100)", 0),
    "sample_rate": ("FLOAT", 1),
    "payload_hash": ("VARCHAR(64)", 1),
    "payload_json": ("JSON", 0),
    "redaction_count": ("INTEGER", 1),
    "status": ("VARCHAR(20)", 1),
    "dataset_case_id": ("INTEGER", 0),
    "annotation_id": ("INTEGER", 0),
    "captured_at": ("DATETIME", 1),
    "created_at": ("DATETIME", 1),
}
SETTINGS_COLUMNS: dict[str, tuple[str, int]] = {
    "id": ("INTEGER", 1),
    "organization_id": ("INTEGER", 1),
    "enabled": ("BOOLEAN", 1),
    "sample_rate": ("FLOAT", 1),
    "condition_json": ("JSON", 0),
    "max_per_day": ("INTEGER", 1),
    "retention_days": ("INTEGER", 1),
    "source": ("VARCHAR(20)", 1),
    "target_dataset_id": ("INTEGER", 0),
    "updated_by": ("INTEGER", 0),
    "created_at": ("DATETIME", 1),
    "updated_at": ("DATETIME", 1),
}
EXPERIMENT_COLUMNS: dict[str, tuple[str, int]] = {
    "id": ("INTEGER", 1),
    "organization_id": ("INTEGER", 1),
    "dataset_id": ("INTEGER", 1),
    "name": ("VARCHAR(200)", 1),
    "config_a_json": ("JSON", 1),
    "config_b_json": ("JSON", 1),
    "status": ("VARCHAR(20)", 1),
    "comparison_json": ("JSON", 0),
    "error_code": ("VARCHAR(50)", 0),
    "created_by": ("INTEGER", 1),
    "started_at": ("DATETIME", 0),
    "finished_at": ("DATETIME", 0),
    "created_at": ("DATETIME", 1),
    "updated_at": ("DATETIME", 1),
}
EXPERIMENT_RUN_COLUMNS: dict[str, tuple[str, int]] = {
    "id": ("INTEGER", 1),
    "experiment_id": ("INTEGER", 1),
    "case_id": ("INTEGER", 1),
    "variant": ("VARCHAR(1)", 1),
    "status": ("VARCHAR(20)", 1),
    "output": ("TEXT", 0),
    "metrics_json": ("JSON", 0),
    "cost_usd": ("FLOAT", 0),
    "latency_ms": ("INTEGER", 0),
    "tokens_in": ("INTEGER", 0),
    "tokens_out": ("INTEGER", 0),
    "error_code": ("VARCHAR(50)", 0),
    "created_at": ("DATETIME", 1),
}
COLUMN_MAP = {
    DATASETS: DATASET_COLUMNS,
    CASES: CASE_COLUMNS,
    ANNOTATIONS: ANNOTATION_COLUMNS,
    SAMPLES: SAMPLE_COLUMNS,
    SAMPLING_SETTINGS: SETTINGS_COLUMNS,
    EXPERIMENTS: EXPERIMENT_COLUMNS,
    EXPERIMENT_RUNS: EXPERIMENT_RUN_COLUMNS,
}

INDEX_MAP = {
    DATASETS: {"ix_eval_datasets_org_scope_created"},
    CASES: {
        "ix_eval_dataset_cases_dataset_created",
        "ix_eval_dataset_cases_dataset_source",
    },
    ANNOTATIONS: {
        "ix_eval_annotations_org_status_id",
        "ix_eval_annotations_annotator_status",
    },
    SAMPLES: {"ix_eval_online_samples_org_status_captured"},
    EXPERIMENTS: {
        "ix_eval_experiments_org_created",
        "ix_eval_experiments_dataset_created",
    },
    EXPERIMENT_RUNS: {"ix_eval_experiment_runs_experiment_variant_status"},
}

# 批次八十三（迁移 087）在 083 表上追加了在线闭环列；083 单迁移产物仍是
# 精确列集（上面的 COLUMN_MAP 断言针对 083 版本），ORM/最新模型允许这些超集列。
BATCH83_EXTRA_COLUMNS = {
    SAMPLES: {
        "run_ref",
        "judged_score",
        "score_json",
        "judge_status",
        "judge_annotator",
        "judge_model",
        "judge_cost_usd",
        "judge_error",
        "judged_at",
    },
    SAMPLING_SETTINGS: {
        "regression_alert_enabled",
        "regression_metric",
        "regression_threshold",
        "regression_min_samples",
        "regression_window_hours",
        "regression_baseline_hours",
    },
}

UNIQUE_CONSTRAINTS = {
    DATASETS: "uq_eval_datasets_org_owner_name",
    CASES: "uq_eval_dataset_cases_dataset_key",
    ANNOTATIONS: "uq_eval_annotations_dataset_case",
    SAMPLES: "uq_eval_online_samples_org_hash",
    SAMPLING_SETTINGS: "uq_eval_sampling_settings_org",
    EXPERIMENT_RUNS: "uq_eval_experiment_runs_experiment_case_variant",
}


def _cfg() -> Config:
    cfg = Config(str(BACKEND_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND_ROOT / "alembic"))
    return cfg


def _table_names(db_path: Path) -> set[str]:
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
            "VALUES (1, 'Org73', '#000000', 0, 0, 0, 7, "
            "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
        )
        conn.commit()


def _legacy_org(db_path: Path):
    with sqlite3.connect(str(db_path)) as conn:
        return conn.execute("SELECT id, name FROM organizations WHERE id=1").fetchone()


def _assert_upgraded(db_path: Path) -> None:
    tables = _table_names(db_path)
    assert tables >= NEW_TABLES
    for table, expected in COLUMN_MAP.items():
        assert _columns(db_path, table) == expected, f"{table} 列不一致"
    for table, indexes in INDEX_MAP.items():
        assert _index_names(db_path, table) >= indexes
    assert _legacy_org(db_path) == (1, "Org73")

    with sqlite3.connect(str(db_path)) as conn:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute(
            "INSERT INTO eval_datasets "
            "(id, organization_id, name, scope, owner_key, created_by, created_at, updated_at) "
            "VALUES (7301, 1, 'ds', 'org', 'org', 7, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
        )
        # (organization_id, owner_key, name) 唯一。
        try:
            conn.execute(
                "INSERT INTO eval_datasets "
                "(id, organization_id, name, scope, owner_key, created_by, created_at, updated_at) "
                "VALUES (7302, 1, 'ds', 'org', 'org', 7, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
            )
        except sqlite3.IntegrityError:
            pass
        else:  # pragma: no cover
            raise AssertionError("uq_eval_datasets_org_owner_name 未生效")
        conn.execute(
            "INSERT INTO eval_dataset_cases "
            "(id, dataset_id, case_key, input, source, created_at) "
            "VALUES (7311, 7301, 'k1', 'q1', 'custom', CURRENT_TIMESTAMP)"
        )
        # (dataset_id, case_key) 唯一。
        try:
            conn.execute(
                "INSERT INTO eval_dataset_cases "
                "(id, dataset_id, case_key, input, source, created_at) "
                "VALUES (7312, 7301, 'k1', 'q2', 'custom', CURRENT_TIMESTAMP)"
            )
        except sqlite3.IntegrityError:
            pass
        else:  # pragma: no cover
            raise AssertionError("uq_eval_dataset_cases_dataset_key 未生效")
        conn.execute(
            "INSERT INTO eval_annotations "
            "(id, organization_id, dataset_id, case_id, status, created_at, updated_at) "
            "VALUES (7321, 1, 7301, 7311, 'pending', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
        )
        # (dataset_id, case_id) 唯一：一个用例只有一个队列项。
        try:
            conn.execute(
                "INSERT INTO eval_annotations "
                "(id, organization_id, dataset_id, case_id, status, created_at, updated_at) "
                "VALUES (7322, 1, 7301, 7311, 'pending', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
            )
        except sqlite3.IntegrityError:
            pass
        else:  # pragma: no cover
            raise AssertionError("uq_eval_annotations_dataset_case 未生效")
        conn.execute(
            "INSERT INTO eval_online_samples "
            "(id, organization_id, source, sample_rate, payload_hash, redaction_count, "
            "status, captured_at, created_at) "
            "VALUES (7331, 1, 'run', 1.0, 'hash-1', 0, 'pending', "
            "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
        )
        try:
            conn.execute(
                "INSERT INTO eval_online_samples "
                "(id, organization_id, source, sample_rate, payload_hash, redaction_count, "
                "status, captured_at, created_at) "
                "VALUES (7332, 1, 'run', 1.0, 'hash-1', 0, 'pending', "
                "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
            )
        except sqlite3.IntegrityError:
            pass
        else:  # pragma: no cover
            raise AssertionError("uq_eval_online_samples_org_hash 未生效")
        conn.execute(
            "INSERT INTO eval_sampling_settings "
            "(id, organization_id, enabled, sample_rate, max_per_day, retention_days, "
            "source, created_at, updated_at) "
            "VALUES (7341, 1, 1, 0.5, 100, 30, 'any', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
        )
        try:
            conn.execute(
                "INSERT INTO eval_sampling_settings "
                "(id, organization_id, enabled, sample_rate, max_per_day, retention_days, "
                "source, created_at, updated_at) "
                "VALUES (7342, 1, 0, 0.0, 10, 7, 'any', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
            )
        except sqlite3.IntegrityError:
            pass
        else:  # pragma: no cover
            raise AssertionError("uq_eval_sampling_settings_org 未生效")
        conn.execute(
            "INSERT INTO eval_experiments "
            "(id, organization_id, dataset_id, name, config_a_json, config_b_json, status, "
            "created_by, created_at, updated_at) "
            "VALUES (7351, 1, 7301, 'exp', '{}', '{}', 'draft', 7, "
            "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
        )
        conn.execute(
            "INSERT INTO eval_experiment_runs "
            "(id, experiment_id, case_id, variant, status, created_at) "
            "VALUES (7361, 7351, 7311, 'a', 'completed', CURRENT_TIMESTAMP)"
        )
        # (experiment_id, case_id, variant) 唯一：幂等续跑不重复。
        try:
            conn.execute(
                "INSERT INTO eval_experiment_runs "
                "(id, experiment_id, case_id, variant, status, created_at) "
                "VALUES (7362, 7351, 7311, 'a', 'completed', CURRENT_TIMESTAMP)"
            )
        except sqlite3.IntegrityError:
            pass
        else:  # pragma: no cover
            raise AssertionError("uq_eval_experiment_runs_experiment_case_variant 未生效")
        conn.rollback()


def _assert_downgraded(db_path: Path) -> None:
    tables = _table_names(db_path)
    assert not (NEW_TABLES & tables)
    assert _legacy_org(db_path) == (1, "Org73")


def test_migration_083_single_head_and_round_trip(tmp_path, monkeypatch):
    from app.core.config import settings

    db_path = tmp_path / "mig_eval_platform_083.db"
    monkeypatch.setattr(settings, "DATABASE_URL", f"sqlite+aiosqlite:///{db_path.as_posix()}")
    cfg = _cfg()

    script = ScriptDirectory.from_config(cfg)
    heads = script.get_heads()
    assert len(heads) == 1, f"迁移必须单头，实际 {heads}"
    chain = [rev.revision for rev in script.iterate_revisions(heads[0], "base")]
    assert NEW_REV in chain and PREV_REV in chain
    assert chain.index(PREV_REV) == chain.index(NEW_REV) + 1, "083 必须紧接 082"
    assert len(NEW_REV) <= 32, "revision id 必须 <= 32（MySQL version_num VARCHAR(32)）"

    command.upgrade(cfg, PREV_REV)
    _seed_legacy(db_path)
    assert not (NEW_TABLES & _table_names(db_path))

    command.upgrade(cfg, NEW_REV)
    _assert_upgraded(db_path)

    # 重复 upgrade 幂等（MySQL 半应用后重放）。
    command.upgrade(cfg, NEW_REV)
    _assert_upgraded(db_path)

    command.downgrade(cfg, PREV_REV)
    _assert_downgraded(db_path)
    # 重复 downgrade 安全。
    command.downgrade(cfg, PREV_REV)

    command.upgrade(cfg, NEW_REV)
    _assert_upgraded(db_path)


def test_orm_create_all_matches_migration_083(tmp_path):
    from app.models import Base

    db_path = tmp_path / "orm_parity_083.db"
    engine = sa.create_engine(f"sqlite:///{db_path.as_posix()}")
    try:
        Base.metadata.create_all(engine)
    finally:
        engine.dispose()
    for table, expected in COLUMN_MAP.items():
        actual = _columns(db_path, table)
        for name, spec in expected.items():
            assert actual.get(name) == spec, f"{table}.{name} ORM/migration 列不一致"
        extra = set(actual) - set(expected)
        assert extra <= BATCH83_EXTRA_COLUMNS.get(table, set()), f"{table} 出现未知额外列 {extra}"
    for table, indexes in INDEX_MAP.items():
        assert _index_names(db_path, table) >= indexes


def test_eval_platform_models_match_migration_083():
    from app.models.eval_platform import (
        EvalAnnotation,
        EvalDataset,
        EvalDatasetCase,
        EvalExperiment,
        EvalExperimentRun,
        EvalOnlineSample,
        EvalSamplingSettings,
    )

    model_map = {
        DATASETS: EvalDataset,
        CASES: EvalDatasetCase,
        ANNOTATIONS: EvalAnnotation,
        SAMPLES: EvalOnlineSample,
        SAMPLING_SETTINGS: EvalSamplingSettings,
        EXPERIMENTS: EvalExperiment,
        EXPERIMENT_RUNS: EvalExperimentRun,
    }
    for table_name, model in model_map.items():
        table = model.__table__
        expected_columns = set(COLUMN_MAP[table_name])
        actual_columns = set(table.columns.keys())
        assert expected_columns <= actual_columns, (
            f"{table_name} ORM 缺少 083 迁移列：{expected_columns - actual_columns}"
        )
        extra = actual_columns - expected_columns
        assert extra <= BATCH83_EXTRA_COLUMNS.get(table_name, set()), (
            f"{table_name} ORM 出现未登记额外列：{extra}"
        )
        assert {index.name for index in table.indexes} >= INDEX_MAP.get(table_name, set())
        assert table.c.created_at.server_default is None
        if table_name in UNIQUE_CONSTRAINTS:
            unique_names = {
                constraint.name
                for constraint in table.constraints
                if isinstance(constraint, sa.UniqueConstraint)
            }
            assert UNIQUE_CONSTRAINTS[table_name] in unique_names

    # 运行行对用例的 FK 在 ORM/迁移两条路径都存在（MySQL 会据此拒绝删除被引用
    # 的用例；SQLite 测试默认不强制 FK，因此服务层另有 409 守卫）。
    case_fk = next(iter(EvalExperimentRun.__table__.c.case_id.foreign_keys), None)
    assert case_fk is not None
    assert case_fk.target_fullname == "eval_dataset_cases.id"

"""批次六十七 P1：索引模型声明 + 迁移 078 护栏。

审计实测缺口：prompt runs 详情 53.9ms（org 索引）vs 4.0ms（变体复合索引）；
workspace/org-skill 列表 filesort；迁移 066/067 的 agent_tasks 复合索引未在
ORM 模型声明（create_all 测试库缺少生产索引布局）。

本文件钉住：
- 模型 ``__table_args__`` 必须声明全部新索引（删除模型索引 → RED）；
- 迁移链单 head：077 → 078；
- 在临时 SQLite 上真实执行 upgrade/downgrade：新索引创建、downgrade 回收，
  且 066/067 拥有的 agent_tasks 索引不被 078 的 downgrade 删除。
"""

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

NEW_INDEXES: tuple[tuple[str, str, list[str]], ...] = (
    (
        "prompt_experiments",
        "ix_prompt_experiments_org_created_id",
        ["organization_id", "created_at", "id"],
    ),
    (
        "prompt_experiments",
        "ix_prompt_experiments_org_status_created_id",
        ["organization_id", "status", "created_at", "id"],
    ),
    (
        "prompt_experiments",
        "ix_prompt_experiments_org_creator_created",
        ["organization_id", "created_by", "created_at"],
    ),
    (
        "prompt_variant_runs",
        "ix_prompt_variant_runs_variant_case_order",
        ["variant_id", "case_index", "case_id"],
    ),
    (
        "workspace_files",
        "ix_workspace_files_org_session_status_path",
        ["organization_id", "session_id", "status", "path"],
    ),
    (
        "org_skill",
        "ix_org_skill_org_status_updated",
        ["organization_id", "status", "updated_at"],
    ),
)

AGENT_TASK_INDEXES: tuple[tuple[str, list[str]], ...] = (
    ("ix_agent_tasks_user_org_created", ["user_id", "organization_id", "created_at"]),
    ("ix_agent_tasks_org_created", ["organization_id", "created_at", "id"]),
    (
        "ix_agent_tasks_org_status_created",
        ["organization_id", "status", "created_at", "id"],
    ),
    (
        "ix_agent_tasks_org_model_created",
        ["organization_id", "primary_model", "created_at", "id"],
    ),
)


def _alembic_config() -> Config:
    cfg = Config(str(BACKEND_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND_DIR / "alembic"))
    return cfg


def test_migration_078_is_single_head_after_077():
    script = ScriptDirectory.from_config(_alembic_config())
    # head 随后续迁移演进：只钉单头 + 078 在祖先链上，不锁死当前 head 编号。
    heads = script.get_heads()
    assert len(heads) == 1
    chain = [rev.revision for rev in script.iterate_revisions(heads[0], "base")]
    assert "078_batch67_perf_indexes" in chain
    revision = script.get_revision("078_batch67_perf_indexes")
    assert revision.down_revision == "077_prompt_playground"
    assert len("078_batch67_perf_indexes") <= 32


def test_models_declare_all_batch67_indexes():
    for table, name, columns in NEW_INDEXES:
        indexes = {index.name: index for index in Base.metadata.tables[table].indexes}
        assert name in indexes, f"{table} 缺少索引 {name}（模型 __table_args__）"
        assert [column.name for column in indexes[name].columns] == columns

    agent_task_indexes = {
        index.name: index for index in Base.metadata.tables["agent_tasks"].indexes
    }
    for name, columns in AGENT_TASK_INDEXES:
        assert name in agent_task_indexes, f"agent_tasks 模型缺少迁移索引声明 {name}"
        assert [column.name for column in agent_task_indexes[name].columns] == columns


def test_migration_078_upgrade_and_downgrade_on_sqlite(tmp_path, monkeypatch):
    db_path = tmp_path / "batch67-migration.db"
    monkeypatch.setattr(settings, "DATABASE_URL", f"sqlite+aiosqlite:///{db_path}")
    cfg = _alembic_config()

    command.upgrade(cfg, "head")
    engine = create_engine(f"sqlite:///{db_path}")
    try:
        inspector = inspect(engine)
        for table, name, _columns in NEW_INDEXES:
            names = {index["name"] for index in inspector.get_indexes(table)}
            assert name in names, f"upgrade 后 {table} 缺少 {name}"
        agent_names = {index["name"] for index in inspector.get_indexes("agent_tasks")}
        for name, _columns in AGENT_TASK_INDEXES:
            assert name in agent_names
    finally:
        engine.dispose()

    command.downgrade(cfg, "077_prompt_playground")
    engine = create_engine(f"sqlite:///{db_path}")
    try:
        inspector = inspect(engine)
        for table, name, _columns in NEW_INDEXES:
            names = {index["name"] for index in inspector.get_indexes(table)}
            assert name not in names, f"downgrade 后 {table} 仍残留 {name}"
        # 066/067 拥有的索引不得被 078 的 downgrade 删除。
        agent_names = {index["name"] for index in inspector.get_indexes("agent_tasks")}
        for name, _columns in AGENT_TASK_INDEXES:
            assert name in agent_names, f"downgrade 误删了 066/067 索引 {name}"
    finally:
        engine.dispose()

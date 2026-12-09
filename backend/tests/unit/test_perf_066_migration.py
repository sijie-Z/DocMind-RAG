"""迁移 066（性能复合索引）单头/建索引/幂等/往返测试。

覆盖：066 是唯一 head 且链条紧接 065；upgrade 在 SQLite 上创建六个复合索引，
列顺序与设计一致，且不新增任何其它索引；upgrade 重复执行幂等；downgrade
只删本迁移创建的六个索引（单列索引等存量索引保持不变），重复执行幂等；
降级后可再次升级恢复。另用 Alembic ``Operations.context`` 直接重复调用迁移
函数，覆盖 MySQL DDL 非事务导致的「半应用」状态。
"""

from __future__ import annotations

import importlib.util
import sqlite3
from pathlib import Path

import sqlalchemy as sa
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory

from alembic import command

BACKEND_ROOT = Path(__file__).resolve().parents[2]
PREV_REV = "065_public_kb_analytics"
NEW_REV = "066_perf_composite_indexes"

# 表 -> {索引名: 期望列顺序}
EXPECTED_INDEXES: dict[str, dict[str, tuple[str, ...]]] = {
    "documents": {
        "ix_documents_org_created": ("organization_id", "created_at"),
    },
    "chat_sessions": {
        "ix_chat_sessions_user_updated": ("user_id", "updated_at"),
    },
    "chat_messages": {
        "ix_chat_messages_session_created": ("session_id", "created_at"),
    },
    "agent_tasks": {
        "ix_agent_tasks_user_org_created": ("user_id", "organization_id", "created_at"),
    },
    "user_activity_logs": {
        "ix_user_activity_logs_created_at": ("created_at",),
    },
    "document_chunks": {
        "ix_document_chunks_document_chunk_index": ("document_id", "chunk_index"),
    },
}

# 存量单列索引：downgrade 绝不能误删（迁移 001/005 创建）。
PREEXISTING_INDEXES = {
    "documents": "ix_documents_organization_id",
    "chat_sessions": "ix_chat_sessions_user_id",
    "chat_messages": "ix_chat_messages_session_id",
    "agent_tasks": "ix_agent_tasks_user_id",
    "document_chunks": "ix_document_chunks_document_id",
}


def _cfg() -> Config:
    cfg = Config(str(BACKEND_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND_ROOT / "alembic"))
    return cfg


def _index_names(db_path: Path, table: str) -> set[str]:
    with sqlite3.connect(str(db_path)) as conn:
        return {row[1] for row in conn.execute(f"PRAGMA index_list({table})").fetchall()}


def _index_columns(db_path: Path, index_name: str) -> tuple[str, ...]:
    with sqlite3.connect(str(db_path)) as conn:
        rows = conn.execute(f"PRAGMA index_info({index_name})").fetchall()
    return tuple(row[2] for row in sorted(rows))


def _index_unique(db_path: Path, index_name: str) -> bool:
    for table in EXPECTED_INDEXES:
        with sqlite3.connect(str(db_path)) as conn:
            for row in conn.execute(f"PRAGMA index_list({table})").fetchall():
                if row[1] == index_name:
                    return bool(row[2])
    raise AssertionError(f"index {index_name} not found")


def _all_index_names(db_path: Path) -> dict[str, set[str]]:
    return {table: _index_names(db_path, table) for table in EXPECTED_INDEXES}


def _load_migration_module():
    path = BACKEND_ROOT / "alembic" / "versions" / "066_perf_composite_indexes.py"
    spec = importlib.util.spec_from_file_location("migration_066_perf_composite_indexes", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run_migration_fn(fn, db_path: Path) -> None:
    """在 Alembic 的 Operations 代理上下文中直接执行迁移函数（模拟重复/半应用）。"""
    engine = sa.create_engine(f"sqlite:///{db_path.as_posix()}")
    try:
        with engine.begin() as conn:
            ctx = MigrationContext.configure(conn)
            with Operations.context(ctx):
                fn()
    finally:
        engine.dispose()


def _assert_indexes_present(db_path: Path, baseline: dict[str, set[str]]) -> None:
    for table, expected in EXPECTED_INDEXES.items():
        names = _index_names(db_path, table)
        for index_name, columns in expected.items():
            assert index_name in names, f"{index_name} 未创建"
            assert _index_columns(db_path, index_name) == columns, (
                f"{index_name} 列顺序不符",
                _index_columns(db_path, index_name),
                columns,
            )
            assert _index_unique(db_path, index_name) is False, f"{index_name} 不应唯一"
        # 除六个目标索引外不得新增任何索引（不重复单列索引）。
        assert names == baseline[table] | set(expected), (table, names, baseline[table])


def _assert_only_baseline(db_path: Path, baseline: dict[str, set[str]]) -> None:
    for table in EXPECTED_INDEXES:
        assert _index_names(db_path, table) == baseline[table], (
            table,
            _index_names(db_path, table),
            baseline[table],
        )


def test_migration_066_single_head_and_round_trip(tmp_path, monkeypatch):
    from app.core.config import settings

    db_path = tmp_path / "mig_perf_066.db"
    monkeypatch.setattr(settings, "DATABASE_URL", f"sqlite+aiosqlite:///{db_path.as_posix()}")
    cfg = _cfg()

    # 单头：066 是唯一 head，且链条紧接 065。
    # 单头：全局仅一个 head；066 必须仍在从 head 到 base 的主链上（批次五十
    # 的 067 已接在 066 之后，故此处不再断言 066 自身是 head）。
    script = ScriptDirectory.from_config(cfg)
    heads = script.get_heads()
    assert len(heads) == 1, f"迁移必须单头，实际 {heads}"
    chain = [rev.revision for rev in script.iterate_revisions(heads[0], "base")]
    assert PREV_REV in chain and NEW_REV in chain
    assert chain.index(PREV_REV) == chain.index(NEW_REV) + 1, "066 必须紧接 065"
    assert len(NEW_REV) <= 32, "revision id 必须 <= 32（MySQL version_num VARCHAR(32)）"

    command.upgrade(cfg, PREV_REV)
    assert db_path.exists()
    baseline = _all_index_names(db_path)
    for table, index_name in PREEXISTING_INDEXES.items():
        assert index_name in baseline[table], f"迁移 065 时应已存在 {index_name}"

    # upgrade：创建六个复合索引，列顺序符合设计。
    command.upgrade(cfg, NEW_REV)
    _assert_indexes_present(db_path, baseline)

    # upgrade 幂等（alembic 层重复执行 + 索引状态不变）。
    command.upgrade(cfg, NEW_REV)
    command.upgrade(cfg, NEW_REV)
    _assert_indexes_present(db_path, baseline)

    # downgrade 只删本迁移的六个索引，存量单列索引全部保留。
    command.downgrade(cfg, PREV_REV)
    _assert_only_baseline(db_path, baseline)
    for table, index_name in PREEXISTING_INDEXES.items():
        assert index_name in _index_names(db_path, table), f"{index_name} 被误删"

    # 重复 downgrade 安全，再升级恢复。
    command.downgrade(cfg, PREV_REV)
    command.upgrade(cfg, NEW_REV)
    command.upgrade(cfg, NEW_REV)
    _assert_indexes_present(db_path, baseline)


def test_migration_066_direct_upgrade_downgrade_idempotent(tmp_path, monkeypatch):
    from app.core.config import settings

    db_path = tmp_path / "mig_perf_066_idempotent.db"
    monkeypatch.setattr(settings, "DATABASE_URL", f"sqlite+aiosqlite:///{db_path.as_posix()}")
    cfg = _cfg()

    command.upgrade(cfg, PREV_REV)
    baseline = _all_index_names(db_path)
    command.upgrade(cfg, NEW_REV)
    _assert_indexes_present(db_path, baseline)

    module = _load_migration_module()

    # 直接重复 upgrade 两次：半应用 / 重复执行必须无副作用。
    _run_migration_fn(module.upgrade, db_path)
    _run_migration_fn(module.upgrade, db_path)
    _assert_indexes_present(db_path, baseline)

    # 直接 downgrade 两次：幂等且只删六个索引。
    _run_migration_fn(module.downgrade, db_path)
    _run_migration_fn(module.downgrade, db_path)
    _assert_only_baseline(db_path, baseline)

    # 索引已缺失但 alembic 版本仍停在 066（模拟 MySQL DDL 半应用）：
    # 走 alembic downgrade 必须不因索引不存在而报错。
    command.downgrade(cfg, PREV_REV)
    _assert_only_baseline(db_path, baseline)

    # 恢复升级仍可完整创建。
    command.upgrade(cfg, NEW_REV)
    _assert_indexes_present(db_path, baseline)

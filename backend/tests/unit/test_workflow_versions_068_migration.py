"""迁移 068（workflow_versions 不可变版本表 + 版本指针/执行绑定列）。

覆盖：单头且紧接 067；upgrade 建表 + ``(workflow_id, version_number)`` 唯一 +
组织/工作流/版本复合索引；``workflows`` / ``workflow_executions`` 新列可空、
历史行保持 NULL（不回填）；存量工作流/执行数据保留；重复 upgrade 幂等；
downgrade 只删本迁移对象、存量索引与数据保留，可再次升级；ORM 元数据一致。
"""

from __future__ import annotations

import importlib.util
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import sqlalchemy as sa
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory

from alembic import command

BACKEND_ROOT = Path(__file__).resolve().parents[2]
PREV_REV = "067_agent_run_usage"
NEW_REV = "068_workflow_versions"
VERSIONS = "workflow_versions"
WORKFLOWS = "workflows"
EXECUTIONS = "workflow_executions"

VERSION_COLUMNS: dict[str, str] = {
    "id": "INTEGER",
    "workflow_id": "INTEGER",
    "organization_id": "INTEGER",
    "version_number": "INTEGER",
    "flow_data": "JSON",
    "name": "VARCHAR(100)",
    "description": "TEXT",
    "created_by": "INTEGER",
    "created_at": "DATETIME",
    "published_at": "DATETIME",
}

WORKFLOW_COLUMNS = ("current_version_id", "published_version_id")
EXECUTION_COLUMNS = ("workflow_version_id", "organization_id", "executed_by")
VERSION_INDEX = "ix_workflow_versions_org_workflow_version"
EXECUTION_INDEX = "ix_workflow_executions_workflow_created"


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


def _column_defaults(db_path: Path, table: str) -> dict[str, object]:
    with sqlite3.connect(str(db_path)) as conn:
        rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    return {row[1]: row[4] for row in rows}


def _index_columns(db_path: Path, index_name: str) -> tuple[str, ...]:
    with sqlite3.connect(str(db_path)) as conn:
        rows = conn.execute(f"PRAGMA index_info({index_name})").fetchall()
    return tuple(row[2] for row in sorted(rows))


def _seed_legacy_rows(db_path: Path) -> None:
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            f"INSERT INTO {WORKFLOWS} "
            "(id, name, description, flow_data, is_active, organization_id, created_by, "
            "created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)",
            (41, "legacy workflow", "legacy desc", '{"nodes": [], "edges": []}', 1, 1, 7),
        )
        conn.execute(
            f"INSERT INTO {EXECUTIONS} "
            "(id, workflow_id, status, input_data, created_at) "
            "VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)",
            (91, 41, "completed", '{"text": "legacy"}'),
        )
        conn.commit()


def _legacy_rows(db_path: Path) -> tuple[tuple, tuple]:
    with sqlite3.connect(str(db_path)) as conn:
        workflow = conn.execute(
            f"SELECT id, name, flow_data FROM {WORKFLOWS} WHERE id = 41"
        ).fetchone()
        execution = conn.execute(
            f"SELECT id, workflow_id, status, input_data FROM {EXECUTIONS} WHERE id = 91"
        ).fetchone()
    return workflow, execution


def _load_migration_module():
    path = BACKEND_ROOT / "alembic" / "versions" / "068_workflow_versions.py"
    spec = importlib.util.spec_from_file_location("migration_068_workflow_versions", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run_migration_fn(fn, db_path: Path) -> None:
    engine = sa.create_engine(f"sqlite:///{db_path.as_posix()}")
    try:
        with engine.begin() as conn:
            ctx = MigrationContext.configure(conn)
            with Operations.context(ctx):
                fn()
    finally:
        engine.dispose()


def _assert_upgraded(db_path: Path) -> None:
    assert VERSIONS in _table_names(db_path)
    version_columns = _columns(db_path, VERSIONS)
    for name, column_type in VERSION_COLUMNS.items():
        assert name in version_columns, f"workflow_versions.{name} 未创建"
        assert version_columns[name][0] == column_type, (name, version_columns[name][0])
    # 历史行/新表不要求 notnull：除主键外全部可空或由应用写入。
    for table, names in ((WORKFLOWS, WORKFLOW_COLUMNS), (EXECUTIONS, EXECUTION_COLUMNS)):
        columns = _columns(db_path, table)
        for name in names:
            assert name in columns, f"{table}.{name} 未创建"
            assert columns[name][1] == 0, f"{table}.{name} 必须可空（历史行不回填）"
    assert _index_names(db_path, VERSIONS) >= {VERSION_INDEX}
    assert _index_columns(db_path, VERSION_INDEX) == (
        "organization_id",
        "workflow_id",
        "version_number",
    )
    # 默认值必须与 ORM 一致（纯 Python default）：server_default 漂移会被 MySQL
    # schema 门禁与 schema-path parity 集成测试抓红。
    assert _column_defaults(db_path, VERSIONS)["created_at"] is None
    assert EXECUTION_INDEX in _index_names(db_path, EXECUTIONS)
    assert _index_columns(db_path, EXECUTION_INDEX) == ("workflow_id", "created_at", "id")

    # 历史行保持 NULL，原数据不动。
    workflow, execution = _legacy_rows(db_path)
    assert workflow[:2] == (41, "legacy workflow")
    assert execution[:3] == (91, 41, "completed")
    with sqlite3.connect(str(db_path)) as conn:
        workflow_versions = conn.execute(
            f"SELECT current_version_id, published_version_id FROM {WORKFLOWS} WHERE id = 41"
        ).fetchone()
        execution_versions = conn.execute(
            f"SELECT workflow_version_id, organization_id, executed_by "
            f"FROM {EXECUTIONS} WHERE id = 91"
        ).fetchone()
    assert workflow_versions == (None, None)
    assert execution_versions == (None, None, None)


def _assert_downgraded(db_path: Path) -> None:
    assert VERSIONS not in _table_names(db_path)
    workflow_columns = _columns(db_path, WORKFLOWS)
    execution_columns = _columns(db_path, EXECUTIONS)
    for name in WORKFLOW_COLUMNS:
        assert name not in workflow_columns
    for name in EXECUTION_COLUMNS:
        assert name not in execution_columns
    assert EXECUTION_INDEX not in _index_names(db_path, EXECUTIONS)
    workflow, execution = _legacy_rows(db_path)
    assert workflow == (41, "legacy workflow", '{"nodes": [], "edges": []}')
    assert execution == (91, 41, "completed", '{"text": "legacy"}')


def test_migration_068_single_head_and_round_trip(tmp_path, monkeypatch):
    from app.core.config import settings

    db_path = tmp_path / "mig_workflow_versions_068.db"
    monkeypatch.setattr(settings, "DATABASE_URL", f"sqlite+aiosqlite:///{db_path.as_posix()}")
    cfg = _cfg()

    script = ScriptDirectory.from_config(cfg)
    heads = script.get_heads()
    # 不锁死「当前最新迁移」——068 之后新增迁移不应让本用例失效；
    # 只要求单头、068 在 head 的祖先链上、且 067 紧邻其前。
    assert len(heads) == 1, f"迁移必须单头，实际 {heads}"
    chain = [rev.revision for rev in script.iterate_revisions(heads[0], "base")]
    assert NEW_REV in chain, f"head {heads[0]} 的链上缺少 068"
    assert PREV_REV in chain, f"head {heads[0]} 的链上缺少 067"
    assert chain.index(PREV_REV) == chain.index(NEW_REV) + 1, "068 必须紧接 067"
    assert len(NEW_REV) <= 32, "revision id 必须 <= 32（MySQL version_num VARCHAR(32)）"

    command.upgrade(cfg, PREV_REV)
    _seed_legacy_rows(db_path)
    baseline_workflow_columns = _columns(db_path, WORKFLOWS)
    baseline_execution_columns = _columns(db_path, EXECUTIONS)
    baseline_agent_columns = _columns(db_path, "agent_tasks")
    baseline_agent_indexes = _index_names(db_path, "agent_tasks")

    command.upgrade(cfg, NEW_REV)
    _assert_upgraded(db_path)

    # 同 workflow 同版本号必须被唯一约束拒绝（并发保存的最终防线）。
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            f"INSERT INTO {VERSIONS} "
            "(workflow_id, organization_id, version_number, flow_data, name, created_at) "
            "VALUES (41, 1, 1, '{}', 'v1', CURRENT_TIMESTAMP)"
        )
        try:
            conn.execute(
                f"INSERT INTO {VERSIONS} "
                "(workflow_id, organization_id, version_number, flow_data, name, created_at) "
                "VALUES (41, 1, 1, '{}', 'dup', CURRENT_TIMESTAMP)"
            )
        except sqlite3.IntegrityError:
            pass
        else:  # pragma: no cover - 唯一约束缺失时明确失败
            raise AssertionError("(workflow_id, version_number) 唯一约束未生效")
        conn.commit()

    # 重复 upgrade 幂等（模拟 MySQL 半应用后重放）。
    command.upgrade(cfg, NEW_REV)
    _assert_upgraded(db_path)

    command.downgrade(cfg, PREV_REV)
    _assert_downgraded(db_path)
    # 本迁移之外的列/索引必须原样保留（downgrade 只删自己的对象）。
    assert _columns(db_path, WORKFLOWS) == baseline_workflow_columns
    assert _columns(db_path, EXECUTIONS) == baseline_execution_columns
    assert _columns(db_path, "agent_tasks") == baseline_agent_columns
    assert _index_names(db_path, "agent_tasks") == baseline_agent_indexes
    # 重复 downgrade 安全。
    command.downgrade(cfg, PREV_REV)

    command.upgrade(cfg, NEW_REV)
    _assert_upgraded(db_path)


def test_migration_068_direct_function_replay_is_idempotent(tmp_path, monkeypatch):
    from app.core.config import settings

    db_path = tmp_path / "mig_workflow_versions_068_replay.db"
    monkeypatch.setattr(settings, "DATABASE_URL", f"sqlite+aiosqlite:///{db_path.as_posix()}")
    cfg = _cfg()
    command.upgrade(cfg, PREV_REV)
    _seed_legacy_rows(db_path)

    module = _load_migration_module()
    # 模拟「CREATE TABLE 成功但 CREATE INDEX 前崩溃」：先手工建表 + 一个索引，
    # 再重放 upgrade，缺失索引必须被补齐且不重复建列。
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            f"CREATE TABLE {VERSIONS} ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, workflow_id INTEGER NOT NULL, "
            "organization_id INTEGER, version_number INTEGER NOT NULL, "
            "flow_data JSON, name VARCHAR(100) NOT NULL, description TEXT, "
            "created_by INTEGER, created_at DATETIME NOT NULL, published_at DATETIME, "
            "CONSTRAINT uq_workflow_versions_workflow_number "
            "UNIQUE (workflow_id, version_number))"
        )
        conn.commit()
    _run_migration_fn(module.upgrade, db_path)
    _assert_upgraded(db_path)
    # 半应用的表已带唯一约束：重放后并发防线必须仍生效。
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            f"INSERT INTO {VERSIONS} "
            "(workflow_id, organization_id, version_number, flow_data, name, created_at) "
            "VALUES (41, 1, 1, '{}', 'v1', CURRENT_TIMESTAMP)"
        )
        try:
            conn.execute(
                f"INSERT INTO {VERSIONS} "
                "(workflow_id, organization_id, version_number, flow_data, name, created_at) "
                "VALUES (41, 1, 1, '{}', 'dup', CURRENT_TIMESTAMP)"
            )
        except sqlite3.IntegrityError:
            pass
        else:  # pragma: no cover
            raise AssertionError("重放后唯一约束未生效")
        conn.commit()
    _run_migration_fn(module.upgrade, db_path)
    _assert_upgraded(db_path)

    _run_migration_fn(module.downgrade, db_path)
    _assert_downgraded(db_path)
    _run_migration_fn(module.downgrade, db_path)
    assert VERSIONS not in _table_names(db_path)


class _RecordingOp:
    """记录 downgrade 的 DDL 调用顺序（SQLite 不强制外键，MySQL 必须按序）。"""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, str | None]] = []

    def get_bind(self):
        return SimpleNamespace(dialect=SimpleNamespace(name="mysql"))

    def create_index(self, name, table_name, _columns=None):
        self.calls.append(("create_index", name, table_name))

    def drop_index(self, name, table_name=None):
        self.calls.append(("drop_index", name, table_name))

    def drop_column(self, table_name, column_name):
        self.calls.append(("drop_column", table_name, column_name))

    def drop_table(self, table_name):
        self.calls.append(("drop_table", table_name, None))


def test_downgrade_drops_execution_references_before_version_table(monkeypatch):
    module = _load_migration_module()
    recorder = _RecordingOp()
    monkeypatch.setattr(module, "op", recorder)
    monkeypatch.setattr(module, "_tables", lambda: {VERSIONS})
    monkeypatch.setattr(
        module,
        "_columns",
        lambda table: (
            set(EXECUTION_COLUMNS)
            if table == EXECUTIONS
            else set(WORKFLOW_COLUMNS)
            if table == WORKFLOWS
            else set()
        ),
    )
    monkeypatch.setattr(
        module,
        "_index_names",
        lambda table: {EXECUTION_INDEX} if table == EXECUTIONS else set(),
    )
    # 模拟 MySQL 068 upgrade 后 005 的隐式 workflow_id 索引已被复合索引替代。
    monkeypatch.setattr(module, "_has_other_workflow_id_index", lambda: False)

    module.downgrade()

    create_index_at = recorder.calls.index(("create_index", "workflow_id", EXECUTIONS))
    drop_index_at = recorder.calls.index(("drop_index", EXECUTION_INDEX, EXECUTIONS))
    assert create_index_at < drop_index_at, "必须先补 FK 支撑索引再删 068 复合索引（MySQL 1553）"

    drop_table_index = recorder.calls.index(("drop_table", VERSIONS, None))
    for index, (kind, table_name, _column) in enumerate(recorder.calls):
        if kind in ("drop_index", "drop_column") and table_name == EXECUTIONS:
            assert index < drop_table_index, "执行记录引用必须先于版本表删除（MySQL 外键）"
    assert any(
        kind == "drop_column" and table_name == WORKFLOWS for kind, table_name, _ in recorder.calls
    )


def test_workflow_version_model_matches_migration_columns():
    from app.models.workflow import Workflow, WorkflowExecution, WorkflowVersion

    table = WorkflowVersion.__table__
    assert set(table.columns.keys()) == set(VERSION_COLUMNS), "ORM 与迁移列不一致"
    assert str(table.c.name.type) == "VARCHAR(100)"
    unique_constraints = {
        constraint.name
        for constraint in table.constraints
        if isinstance(constraint, sa.UniqueConstraint)
    }
    assert "uq_workflow_versions_workflow_number" in unique_constraints
    assert "current_version_id" in Workflow.__table__.columns
    assert "published_version_id" in Workflow.__table__.columns
    assert "workflow_version_id" in WorkflowExecution.__table__.columns
    assert "organization_id" in WorkflowExecution.__table__.columns
    assert "executed_by" in WorkflowExecution.__table__.columns
    # 迁移只加可空列；ORM 不得声明 DB 外键（两条建库路径必须同形）。
    for column_name in EXECUTION_COLUMNS:
        assert not WorkflowExecution.__table__.c[column_name].foreign_keys, column_name
    assert WorkflowVersion.__table__.c.created_at.server_default is None

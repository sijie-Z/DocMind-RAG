"""工作流不可变版本 / 发布 / 回滚（批次五十一）：迁移 068。

新增 ``workflow_versions`` 表，并给 ``workflows`` / ``workflow_executions``
补充版本指针列：

- ``workflow_versions``：每次保存生成一行不可变快照（``flow_data`` JSON +
  ``name`` / ``description`` 快照），``(workflow_id, version_number)`` 唯一；
  ``published_at`` 只记录首次发布时刻（内容本身永不改写）。
  复合索引 ``(organization_id, workflow_id, version_number)`` 支撑组织级
  版本列表 / diff 查询。
- ``workflows.current_version_id`` / ``published_version_id``：当前草稿版本
  与已发布版本（可空；历史工作流保持 NULL，由首次保存懒生成版本）。
  两列使用**无数据库外键的软引用**：``workflow_versions.workflow_id`` 已外键
  引用 ``workflows``，再加反向外键会形成循环（MySQL 级联/删除路径复杂），
  归属由应用层校验（版本必须属于同一 workflow / organization）。
- ``workflow_executions.workflow_version_id`` / ``organization_id`` /
  ``executed_by``：新执行写入绑定版本与归属；历史执行保持 NULL（不猜测），
  前端如实显示「未知版本」。

MySQL DDL 不支持事务回滚（隐式提交），upgrade / downgrade 都按表/列/索引的
**实际存在性**判断，重复执行安全；downgrade 只删除本迁移创建的对象，绝不
触碰其它列/索引/存量数据。``workflow_versions`` 是纯新增表，不删除任何旧列。
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "068_workflow_versions"
down_revision = "067_agent_run_usage"
branch_labels = None
depends_on = None

VERSIONS = "workflow_versions"
WORKFLOWS = "workflows"
EXECUTIONS = "workflow_executions"
ORGANIZATIONS = "organizations"
USERS = "users"

VERSION_INDEXES: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "ix_workflow_versions_org_workflow_version",
        ("organization_id", "workflow_id", "version_number"),
    ),
)

# workflows 上的版本指针（软引用，不建循环外键）。
WORKFLOW_COLUMNS: tuple[tuple[str, sa.types.TypeEngine], ...] = (
    ("current_version_id", sa.Integer()),
    ("published_version_id", sa.Integer()),
)

# 执行记录上的版本绑定与归属（可空；历史行不回填）。
EXECUTION_COLUMNS: tuple[tuple[str, sa.types.TypeEngine], ...] = (
    ("workflow_version_id", sa.Integer()),
    ("organization_id", sa.Integer()),
    ("executed_by", sa.Integer()),
)

EXECUTION_INDEXES: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "ix_workflow_executions_workflow_created",
        ("workflow_id", "created_at", "id"),
    ),
)


def _tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def _columns(table: str) -> set[str]:
    return {column["name"] for column in sa.inspect(op.get_bind()).get_columns(table)}


def _index_names(table: str) -> set[str]:
    return {index["name"] for index in sa.inspect(op.get_bind()).get_indexes(table)}


def _ensure_version_indexes() -> None:
    """补齐缺失索引（幂等）：Alembic 会把 create_table 内联索引拆成独立 DDL。

    - 表已存在但缺索引（CREATE TABLE 与 CREATE INDEX 之间崩溃）时重建；
    - 列不全的半应用表跳过对应索引，避免 create_index 因缺列失败。
    """
    existing = _index_names(VERSIONS)
    columns = _columns(VERSIONS)
    for name, index_columns in VERSION_INDEXES:
        if name in existing:
            continue
        if all(column in columns for column in index_columns):
            op.create_index(name, VERSIONS, list(index_columns))


def _ensure_execution_indexes() -> None:
    existing = _index_names(EXECUTIONS)
    columns = _columns(EXECUTIONS)
    for name, index_columns in EXECUTION_INDEXES:
        if name in existing:
            continue
        if all(column in columns for column in index_columns):
            op.create_index(name, EXECUTIONS, list(index_columns))


def upgrade() -> None:
    if VERSIONS not in _tables():
        op.create_table(
            VERSIONS,
            sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
            sa.Column("workflow_id", sa.Integer(), nullable=False),
            sa.Column("organization_id", sa.Integer(), nullable=True),
            sa.Column(
                "version_number",
                sa.Integer(),
                nullable=False,
                comment="工作流内递增版本号（从 1 开始）",
            ),
            sa.Column(
                "flow_data",
                sa.JSON(),
                nullable=True,
                comment="不可变流程快照（节点/边/运行限制）",
            ),
            sa.Column(
                "name",
                sa.String(length=100),
                nullable=False,
                comment="版本创建时的工作流名称快照",
            ),
            sa.Column(
                "description",
                sa.Text(),
                nullable=True,
                comment="版本创建时的工作流描述快照",
            ),
            sa.Column("created_by", sa.Integer(), nullable=True),
            sa.Column(
                "created_at",
                sa.DateTime(),
                nullable=False,
                comment="版本创建时间（naive UTC）",
            ),
            sa.Column(
                "published_at",
                sa.DateTime(),
                nullable=True,
                comment="首次发布时间（naive UTC）；从未发布为 NULL",
            ),
            sa.ForeignKeyConstraint(
                ["workflow_id"],
                [f"{WORKFLOWS}.id"],
                name="fk_workflow_versions_workflow",
            ),
            sa.ForeignKeyConstraint(
                ["organization_id"],
                [f"{ORGANIZATIONS}.id"],
                name="fk_workflow_versions_organization",
            ),
            sa.ForeignKeyConstraint(
                ["created_by"],
                [f"{USERS}.id"],
                name="fk_workflow_versions_created_by",
            ),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint(
                "workflow_id",
                "version_number",
                name="uq_workflow_versions_workflow_number",
            ),
            sa.Index(
                "ix_workflow_versions_org_workflow_version",
                "organization_id",
                "workflow_id",
                "version_number",
            ),
            comment="工作流不可变版本快照（每次保存一行）",
        )
    _ensure_version_indexes()

    existing_workflow_columns = _columns(WORKFLOWS)
    for name, column_type in WORKFLOW_COLUMNS:
        if name in existing_workflow_columns:
            continue
        op.add_column(
            WORKFLOWS,
            sa.Column(
                name,
                column_type,
                nullable=True,
                comment="软引用 workflow_versions.id（当前草稿 / 已发布）",
            ),
        )

    existing_execution_columns = _columns(EXECUTIONS)
    for name, column_type in EXECUTION_COLUMNS:
        if name in existing_execution_columns:
            continue
        op.add_column(EXECUTIONS, sa.Column(name, column_type, nullable=True))
    _ensure_execution_indexes()


def _has_other_workflow_id_index() -> bool:
    inspector = sa.inspect(op.get_bind())
    for index in inspector.get_indexes(EXECUTIONS):
        if index.get("name") == EXECUTION_INDEXES[0][0]:
            continue
        column_names = index.get("column_names") or []
        if column_names and column_names[0] == "workflow_id":
            return True
    return False


def _ensure_mysql_fk_supporting_index() -> None:
    """MySQL 005 内联外键的隐式 ``workflow_id`` 索引会被 068 复合索引替代。

    InnoDB 在已有 FK 的表上创建以 ``workflow_id`` 打头的复合索引后，会移除
    原先外键自动生成的隐式索引（实测 MySQL 8.0）。downgrade 若直接 DROP 复合
    索引会触发 1553「Cannot drop index ... needed in a foreign key constraint」。
    因此在删索引前确认仍有另一个以 ``workflow_id`` 打头的索引；没有就补建
    ``workflow_id``（与 005 隐式索引同名），再删 068 复合索引。
    """
    if op.get_bind().dialect.name != "mysql":
        return
    if _has_other_workflow_id_index():
        return
    op.create_index("workflow_id", EXECUTIONS, ["workflow_id"])


def downgrade() -> None:
    # 先删执行记录上的索引/列（workflow_versions 的引用方），再删 workflows
    # 指针列，最后删版本表——避免 MySQL 因残留外键拒绝 drop_table。
    _ensure_mysql_fk_supporting_index()
    existing_execution_indexes = _index_names(EXECUTIONS)
    for name, _columns_tuple in EXECUTION_INDEXES:
        if name in existing_execution_indexes:
            op.drop_index(name, table_name=EXECUTIONS)

    existing_execution_columns = _columns(EXECUTIONS)
    for name, _column_type in reversed(EXECUTION_COLUMNS):
        if name in existing_execution_columns:
            op.drop_column(EXECUTIONS, name)

    existing_workflow_columns = _columns(WORKFLOWS)
    for name, _column_type in reversed(WORKFLOW_COLUMNS):
        if name in existing_workflow_columns:
            op.drop_column(WORKFLOWS, name)

    if VERSIONS in _tables():
        op.drop_table(VERSIONS)

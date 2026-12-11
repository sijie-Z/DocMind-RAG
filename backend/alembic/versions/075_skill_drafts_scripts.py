"""技能个人草稿、版本脚本与组织脚本开关（批次六十）：迁移 075。

变更（全部幂等）：

- 新表 ``user_skill_drafts``：作者私有草稿；提交后只读留档。FK 随组织/用户
  级联清理，来源技能删除时 SET NULL（草稿不随技能消失）。
- ``org_skill_version`` 新增 ``script_entry`` / ``script_source`` /
  ``script_sha256``：可选脚本与结构化 payload 分离，脚本有独立内容哈希。
- ``organization_settings`` 新增 ``skill_scripts_enabled``：默认 NULL=关闭；
  只有显式 True 才允许技能携带/执行脚本（执行仍受 Docker 沙箱约束）。

downgrade 只回收本迁移新增的对象：先删索引/表，再删列；SQLite 用 batch
模式重建表（保留既有数据）。不删除任何既有技能/版本/设置行。
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import mysql

from alembic import op

revision = "075_skill_drafts_scripts"
down_revision = "074_workspace_object_ref_index"
branch_labels = None
depends_on = None

DRAFTS = "user_skill_drafts"
VERSIONS = "org_skill_version"
SETTINGS = "organization_settings"
DRAFT_OWNER_INDEX = "ix_user_skill_draft_owner"

SCRIPT_COLUMNS: dict[str, sa.Column] = {
    "script_entry": sa.Column(
        "script_entry", sa.String(length=64), nullable=True, comment="脚本入口文件名（仅 .py）"
    ),
    "script_source": sa.Column(
        "script_source",
        sa.Text().with_variant(mysql.LONGTEXT(), "mysql"),
        nullable=True,
        comment="脚本源码（有界；仅 Docker 沙箱执行）",
    ),
    "script_sha256": sa.Column(
        "script_sha256", sa.String(length=64), nullable=True, comment="脚本源码 SHA-256"
    ),
}

DRAFT_COLUMNS: list[sa.Column] = [
    sa.Column("id", sa.String(length=36), primary_key=True, nullable=False),
    sa.Column(
        "organization_id",
        sa.Integer(),
        sa.ForeignKey("organizations.id", ondelete="CASCADE"),
        nullable=False,
        comment="所属组织（租户隔离键）",
    ),
    sa.Column(
        "user_id",
        sa.Integer(),
        sa.ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        comment="草稿所有者（唯一可读写者）",
    ),
    sa.Column(
        "source_skill_id",
        sa.String(length=36),
        sa.ForeignKey("org_skill.id", ondelete="SET NULL"),
        nullable=True,
        comment="克隆来源组织技能 id（仅元数据）",
    ),
    sa.Column("source_version_no", sa.Integer(), nullable=True, comment="克隆来源版本号"),
    sa.Column("name", sa.String(length=100), nullable=False, comment="技能名称"),
    sa.Column("description", sa.String(length=300), nullable=True, comment="说明（仅 UI）"),
    sa.Column("payload_json", sa.JSON(), nullable=False, comment="结构化 payload"),
    sa.Column("payload_sha256", sa.String(length=64), nullable=False, comment="payload 哈希"),
    sa.Column("script_entry", sa.String(length=64), nullable=True),
    sa.Column(
        "script_source",
        sa.Text().with_variant(mysql.LONGTEXT(), "mysql"),
        nullable=True,
    ),
    sa.Column("script_sha256", sa.String(length=64), nullable=True),
    sa.Column(
        "status",
        sa.String(length=16),
        nullable=False,
        comment="draft/submitted/discarded",
    ),
    sa.Column("submitted_skill_id", sa.String(length=36), nullable=True),
    sa.Column("submitted_version_no", sa.Integer(), nullable=True),
    sa.Column(
        "created_at",
        sa.DateTime(timezone=True).with_variant(mysql.DATETIME(fsp=6), "mysql"),
        nullable=False,
        server_default=sa.func.now(),
    ),
    sa.Column(
        "updated_at",
        sa.DateTime(timezone=True).with_variant(mysql.DATETIME(fsp=6), "mysql"),
        nullable=True,
    ),
]


def _tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def _columns(table: str) -> set[str]:
    return {column["name"] for column in sa.inspect(op.get_bind()).get_columns(table)}


def _index_names(table: str) -> set[str]:
    try:
        return {index["name"] for index in sa.inspect(op.get_bind()).get_indexes(table)}
    except Exception:  # pragma: no cover — 方言不支持 introspection
        return set()


def _unique_names(table: str) -> set[str]:
    try:
        return {
            constraint["name"]
            for constraint in sa.inspect(op.get_bind()).get_unique_constraints(table)
            if constraint.get("name")
        }
    except Exception:  # pragma: no cover — 方言不支持 introspection
        return set()


def _ensure_column(table: str, column: sa.Column) -> None:
    if table in _tables() and column.name not in _columns(table):
        op.add_column(table, column)


def upgrade() -> None:
    if DRAFTS not in _tables():
        op.create_table(DRAFTS, *DRAFT_COLUMNS)
    if DRAFT_OWNER_INDEX not in (_index_names(DRAFTS) | _unique_names(DRAFTS)):
        op.create_index(
            DRAFT_OWNER_INDEX,
            DRAFTS,
            ["organization_id", "user_id", "status"],
        )

    for column in SCRIPT_COLUMNS.values():
        _ensure_column(VERSIONS, column)

    _ensure_column(
        SETTINGS,
        sa.Column(
            "skill_scripts_enabled",
            sa.Boolean(),
            nullable=True,
            comment="是否允许组织技能携带/执行脚本；NULL/False=关闭",
        ),
    )


def downgrade() -> None:
    tables = _tables()

    # 先删本迁移的新对象，再回收既有表上的新增列。
    # 注意：不要显式 drop_index(ix_user_skill_draft_owner)——该索引服务于
    # organization_id 外键；MySQL 会以 1553（索引被 FK 需要）拒绝先删索引。
    # drop_table 会连同其索引/外键一起回收。
    if DRAFTS in tables:
        op.drop_table(DRAFTS)

    if VERSIONS in tables:
        existing = _columns(VERSIONS)
        with op.batch_alter_table(VERSIONS) as batch:
            for name in SCRIPT_COLUMNS:
                if name in existing:
                    batch.drop_column(name)

    if SETTINGS in tables and "skill_scripts_enabled" in _columns(SETTINGS):
        with op.batch_alter_table(SETTINGS) as batch:
            batch.drop_column("skill_scripts_enabled")

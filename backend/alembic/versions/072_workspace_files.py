"""会话工作区（批次五十八）：迁移 072。

创建两张表（幂等、单 head、MySQL 安全 downgrade）：

- ``workspace_files``：会话工作区 manifest（虚拟相对路径、大小、sha256、MIME、
  active/deleted 状态、对象名、TTL）；唯一 ``(org, user, session, path)`` 是
  文件身份；``(org, session)`` / ``(session, status)`` / ``(status, expires_at)``
  服务列表与 reaper。
- ``workspace_usage``：组织（``session_id=""``）与会话两级 bytes/files 计数；
  唯一 ``(organization_id, session_id)``；写入前在同一事务内条件更新。

MySQL DDL 非事务：upgrade 逐表判断存在性、逐列补缺、索引缺失单独补建；
downgrade 只删本迁移创建的两张表（先用量、再文件），绝不触碰其它表。
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import mysql

from alembic import op

revision = "072_workspace_files"
down_revision = "071_im_gateway"
branch_labels = None
depends_on = None

FILES = "workspace_files"
USAGE = "workspace_usage"

FILE_INDEXES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("ix_workspace_files_org_session", ("organization_id", "session_id")),
    ("ix_workspace_files_session_status", ("session_id", "status")),
    ("ix_workspace_files_status_expires", ("status", "expires_at")),
)


def _dt_type() -> sa.DateTime:
    """与模型一致的 MySQL 微秒精度时间类型（schema 校验同源）。"""
    return sa.DateTime(timezone=True).with_variant(mysql.DATETIME(fsp=6), "mysql")


FILE_COLUMNS: dict[str, sa.Column] = {
    "organization_id": sa.Column(
        "organization_id",
        sa.Integer(),
        sa.ForeignKey("organizations.id", ondelete="CASCADE"),
        nullable=False,
        comment="所属组织（租户根）",
    ),
    "user_id": sa.Column(
        "user_id",
        sa.Integer(),
        sa.ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        comment="所属用户（会话归属者）",
    ),
    "session_id": sa.Column(
        "session_id",
        sa.String(length=36),
        nullable=False,
        comment="聊天会话 id（无外键：会话清理不阻塞工作区回收）",
    ),
    "path": sa.Column(
        "path",
        sa.String(length=512),
        nullable=False,
        comment="会话内规范化相对路径（/ 分隔）",
    ),
    "size": sa.Column("size", sa.BigInteger(), nullable=False, comment="内容字节数"),
    "sha256": sa.Column("sha256", sa.String(length=64), nullable=False, comment="内容 SHA-256"),
    "mime_type": sa.Column(
        "mime_type", sa.String(length=128), nullable=False, comment="MIME（白名单校验）"
    ),
    "storage_object_name": sa.Column(
        "storage_object_name",
        sa.String(length=1024),
        nullable=False,
        comment="MinIO 对象名（服务端生成，永不外泄）",
    ),
    "status": sa.Column(
        "status",
        sa.String(length=16),
        nullable=False,
        server_default="active",
        comment="active/deleted（deleted = 待回收 tombstone）",
    ),
    "created_by": sa.Column(
        "created_by",
        sa.Integer(),
        sa.ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        comment="写入者（工具/用户；可空）",
    ),
    "created_at": sa.Column(
        "created_at",
        _dt_type(),
        nullable=False,
        server_default=sa.func.now(),
        comment="创建时间（UTC）",
    ),
    "updated_at": sa.Column("updated_at", _dt_type(), nullable=True, comment="更新时间（UTC）"),
    "expires_at": sa.Column(
        "expires_at",
        _dt_type(),
        nullable=True,
        comment="TTL 到期时间；NULL = 不自动过期",
    ),
    "deleted_at": sa.Column("deleted_at", _dt_type(), nullable=True, comment="删除时间（UTC）"),
}

USAGE_INDEXES: tuple[tuple[str, tuple[str, ...]], ...] = ()

USAGE_COLUMNS: dict[str, sa.Column] = {
    "organization_id": sa.Column(
        "organization_id",
        sa.Integer(),
        sa.ForeignKey("organizations.id", ondelete="CASCADE"),
        nullable=False,
        comment="所属组织",
    ),
    "session_id": sa.Column(
        "session_id",
        sa.String(length=36),
        nullable=False,
        server_default="",
        comment="会话 id；空串 = 组织聚合行",
    ),
    "total_bytes": sa.Column(
        "total_bytes",
        sa.BigInteger(),
        nullable=False,
        server_default="0",
        comment="已用字节",
    ),
    "total_files": sa.Column(
        "total_files",
        sa.Integer(),
        nullable=False,
        server_default="0",
        comment="文件数",
    ),
    "updated_at": sa.Column("updated_at", _dt_type(), nullable=True, comment="更新时间（UTC）"),
}


def _tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def _columns(table: str) -> set[str]:
    return {column["name"] for column in sa.inspect(op.get_bind()).get_columns(table)}


def _index_names(table: str) -> set[str]:
    return {index["name"] for index in sa.inspect(op.get_bind()).get_indexes(table)}


def _ensure_columns(table: str, columns: dict[str, sa.Column]) -> None:
    existing = _columns(table)
    for name, column in columns.items():
        if name not in existing:
            op.add_column(table, column)


def _ensure_indexes(table: str, indexes: tuple[tuple[str, tuple[str, ...]], ...]) -> None:
    """补齐缺失索引（幂等）：CREATE TABLE 与 CREATE INDEX 之间崩溃可重放。"""
    existing = _index_names(table)
    columns = _columns(table)
    for name, index_columns in indexes:
        if name in existing:
            continue
        if all(column in columns for column in index_columns):
            op.create_index(name, table, list(index_columns))


def upgrade() -> None:
    existing_tables = _tables()

    if FILES not in existing_tables:
        op.create_table(
            FILES,
            sa.Column("id", sa.String(length=36), primary_key=True),
            *[column.copy() for column in FILE_COLUMNS.values()],
            sa.UniqueConstraint(
                "organization_id",
                "user_id",
                "session_id",
                "path",
                name="uq_workspace_files_scope_path",
            ),
        )
    else:
        _ensure_columns(FILES, FILE_COLUMNS)
    _ensure_indexes(FILES, FILE_INDEXES)

    if USAGE not in existing_tables:
        op.create_table(
            USAGE,
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            *[column.copy() for column in USAGE_COLUMNS.values()],
            sa.UniqueConstraint("organization_id", "session_id", name="uq_workspace_usage_scope"),
        )
    else:
        _ensure_columns(USAGE, USAGE_COLUMNS)
    _ensure_indexes(USAGE, USAGE_INDEXES)


def downgrade() -> None:
    tables = _tables()
    if USAGE in tables:
        op.drop_table(USAGE)
    if FILES in tables:
        op.drop_table(FILES)

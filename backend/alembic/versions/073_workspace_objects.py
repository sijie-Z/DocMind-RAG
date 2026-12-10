"""会话工作区对象登记表（批次五十八评审 M2）：迁移 073。

``workspace_objects`` 一行 = 一个已知 MinIO 对象 key。写入方在提交 manifest
引用前先登记并锁定该行；孤儿 GC 锁定同一行、同事务内重新统计引用后才删除
对象+行，消除「GC 扫描后并发写者提交引用」的 TOCTOU。

upgrade 幂等：建表/补列/补索引；并把既有 manifest 中的对象 key 回填登记。
downgrade 只删本迁移创建的表。
"""

from __future__ import annotations

import hashlib

import sqlalchemy as sa
from sqlalchemy.dialects import mysql

from alembic import op

revision = "073_workspace_objects"
down_revision = "072_workspace_files"
branch_labels = None
depends_on = None

OBJECTS = "workspace_objects"


def _dt_type() -> sa.DateTime:
    """与模型一致的 MySQL 微秒精度时间类型（schema 校验同源）。"""
    return sa.DateTime(timezone=True).with_variant(mysql.DATETIME(fsp=6), "mysql")


OBJECT_COLUMNS: dict[str, sa.Column] = {
    "object_key_hash": sa.Column(
        "object_key_hash", sa.String(length=64), nullable=False, comment="对象 key 的 SHA-256"
    ),
    "object_name": sa.Column(
        "object_name", sa.String(length=1024), nullable=False, comment="MinIO 对象 key"
    ),
    "created_at": sa.Column("created_at", _dt_type(), nullable=False, server_default=sa.func.now()),
    "last_touched_at": sa.Column("last_touched_at", _dt_type(), nullable=True),
    "updated_at": sa.Column("updated_at", _dt_type(), nullable=True),
}


def _tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def _columns(table: str) -> set[str]:
    return {column["name"] for column in sa.inspect(op.get_bind()).get_columns(table)}


def _index_names(table: str) -> set[str]:
    return {index["name"] for index in sa.inspect(op.get_bind()).get_indexes(table)}


def _unique_names(table: str) -> set[str]:
    try:
        return {
            constraint["name"]
            for constraint in sa.inspect(op.get_bind()).get_unique_constraints(table)
            if constraint.get("name")
        }
    except Exception:  # pragma: no cover — 方言不支持 introspection
        return set()


def _ensure_columns(table: str) -> None:
    existing = _columns(table)
    for name, column in OBJECT_COLUMNS.items():
        if name not in existing:
            op.add_column(table, column)


def _ensure_indexes(table: str) -> None:
    existing = _index_names(table) | _unique_names(table)
    columns = _columns(table)
    if "uq_workspace_objects_key_hash" not in existing and "object_key_hash" in columns:
        op.create_index(
            "uq_workspace_objects_key_hash",
            table,
            ["object_key_hash"],
            unique=True,
        )
    if "ix_workspace_objects_created" not in existing and "created_at" in columns:
        op.create_index("ix_workspace_objects_created", table, ["created_at"])


def _backfill() -> None:
    bind = op.get_bind()
    if "workspace_files" not in _tables():
        return
    rows = bind.execute(
        sa.text("SELECT DISTINCT storage_object_name FROM workspace_files")
    ).fetchall()
    existing = {
        row[0]
        for row in bind.execute(sa.text("SELECT object_key_hash FROM workspace_objects")).fetchall()
    }
    pending = []
    for (object_name,) in rows:
        if not object_name:
            continue
        digest = hashlib.sha256(str(object_name).encode("utf-8")).hexdigest()
        if digest in existing:
            continue
        pending.append({"hash": digest, "name": object_name})
        existing.add(digest)
    for item in pending:
        bind.execute(
            sa.text(
                "INSERT INTO workspace_objects (object_key_hash, object_name, created_at) "
                "VALUES (:hash, :name, CURRENT_TIMESTAMP)"
            ),
            item,
        )


def upgrade() -> None:
    if OBJECTS not in _tables():
        op.create_table(
            OBJECTS,
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            *[column.copy() for column in OBJECT_COLUMNS.values()],
            sa.UniqueConstraint("object_key_hash", name="uq_workspace_objects_key_hash"),
        )
    else:
        _ensure_columns(OBJECTS)
    _ensure_indexes(OBJECTS)
    _backfill()


def downgrade() -> None:
    if OBJECTS in _tables():
        op.drop_table(OBJECTS)

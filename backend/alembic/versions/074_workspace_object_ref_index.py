"""对象 key 引用查询索引（批次五十八 M2 当前读）：迁移 074。

GC 锁登记行后需要 ``SELECT ... FOR UPDATE WHERE storage_object_name=?`` 做
当前读重数；没有索引会全表扫描并锁住大量 manifest 行。MySQL 对 VARCHAR(1024)
utf8mb4 建完整索引超长，因此建 191 字符前缀索引（SQLite 忽略长度）。

幂等：索引已存在则跳过；downgrade 只删本迁移索引。
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "074_workspace_object_ref_index"
down_revision = "073_workspace_objects"
branch_labels = None
depends_on = None

FILES = "workspace_files"
INDEX = "ix_workspace_files_object_name"


def _tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def _index_names(table: str) -> set[str]:
    return {index["name"] for index in sa.inspect(op.get_bind()).get_indexes(table)}


def _columns(table: str) -> set[str]:
    return {column["name"] for column in sa.inspect(op.get_bind()).get_columns(table)}


def upgrade() -> None:
    if FILES not in _tables():
        return
    if INDEX in _index_names(FILES):
        return
    if "storage_object_name" in _columns(FILES):
        op.create_index(
            INDEX,
            FILES,
            ["storage_object_name"],
            mysql_length=191,
        )


def downgrade() -> None:
    if FILES in _tables() and INDEX in _index_names(FILES):
        op.drop_index(INDEX, table_name=FILES)

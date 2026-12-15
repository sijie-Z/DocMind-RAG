"""Per-KB 切块配置与 parent/child 分块角色（批次八十四）：迁移 088。

单 head 087→088，全部 DDL 先 inspect 再执行，可重复 upgrade/downgrade：

- ``knowledge_bases`` 新增 per-KB 切块配置列（默认值保持既有行为）：
  ``chunk_strategy``（默认 lexical_hash）、``chunk_size``（1200）、
  ``chunk_overlap``（0）、``parent_chunk_size``（2400）。
- ``document_chunks`` 新增 ``role``（默认 child）与 ``parent_id``（可空，
  parent_child 子块指向父块 chunk id）。
- 索引：``ix_document_chunks_parent_id``、``ix_document_chunks_document_role``。

存量行升级后获得默认配置（lexical_hash/1200/0/2400）与 role=child，行为与
旧版逐字一致；downgrade 只回收本迁移新增的列/索引，不触碰既有行。
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "088_kb_chunk_config"
down_revision = "087_eval_online_loop"
branch_labels = None
depends_on = None

KB_TABLE = "knowledge_bases"
CHUNK_TABLE = "document_chunks"

KB_COLUMNS: tuple[sa.Column, ...] = (
    sa.Column(
        "chunk_strategy",
        sa.String(20),
        nullable=False,
        server_default="lexical_hash",
        comment="切块策略: fixed/clause/lexical_hash/qa/parent_child",
    ),
    sa.Column(
        "chunk_size",
        sa.Integer(),
        nullable=False,
        server_default="1200",
        comment="子块/普通块目标字符数",
    ),
    sa.Column(
        "chunk_overlap",
        sa.Integer(),
        nullable=False,
        server_default="0",
        comment="相邻块重叠字符数（必须小于 chunk_size）",
    ),
    sa.Column(
        "parent_chunk_size",
        sa.Integer(),
        nullable=False,
        server_default="2400",
        comment="parent_child 父块目标字符数",
    ),
)

CHUNK_COLUMNS: tuple[sa.Column, ...] = (
    sa.Column(
        "role",
        sa.String(16),
        nullable=False,
        server_default="child",
        comment="分块角色: child（默认，参与检索）/ parent（父块，仅上下文展开）",
    ),
    sa.Column(
        "parent_id",
        sa.String(36),
        nullable=True,
        comment="父块 chunk id（parent_child 子块；普通块为 NULL）",
    ),
)

CHUNK_INDEXES: tuple[tuple[str, list[str]], ...] = (
    ("ix_document_chunks_parent_id", ["parent_id"]),
    ("ix_document_chunks_document_role", ["document_id", "role"]),
)


def _tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def _columns(table: str) -> set[str]:
    try:
        return {column["name"] for column in sa.inspect(op.get_bind()).get_columns(table)}
    except Exception:  # pragma: no cover - dialect introspection unavailable
        return set()


def _index_names(table: str) -> set[str]:
    try:
        return {index["name"] for index in sa.inspect(op.get_bind()).get_indexes(table)}
    except Exception:  # pragma: no cover
        return set()


def _add_columns(table: str, columns: tuple[sa.Column, ...]) -> None:
    if table not in _tables():
        return
    existing = _columns(table)
    for column in columns:
        if column.name not in existing:
            op.add_column(table, column)


def upgrade() -> None:
    _add_columns(KB_TABLE, KB_COLUMNS)
    _add_columns(CHUNK_TABLE, CHUNK_COLUMNS)
    if CHUNK_TABLE in _tables():
        existing = _index_names(CHUNK_TABLE)
        for name, columns in CHUNK_INDEXES:
            if name not in existing:
                op.create_index(name, CHUNK_TABLE, list(columns))


def downgrade() -> None:
    if CHUNK_TABLE in _tables():
        existing = _index_names(CHUNK_TABLE)
        for name, _columns_spec in reversed(CHUNK_INDEXES):
            if name in existing:
                op.drop_index(name, table_name=CHUNK_TABLE)
    for table, columns in ((CHUNK_TABLE, CHUNK_COLUMNS), (KB_TABLE, KB_COLUMNS)):
        if table not in _tables():
            continue
        existing = _columns(table)
        for column in reversed(columns):
            if column.name in existing:
                op.drop_column(table, column.name)

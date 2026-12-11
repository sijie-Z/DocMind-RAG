"""引用完整性 / 稳定证据身份：迁移 079（单 head 078→079，全部幂等）。

P0-1 / P11：引用必须可核验，重建后不能静默指向新文本。

- ``documents.version_seq``：文档族（document_id）内的内容版本序。迁移给
  所有既有文档补 1；只有规范化证据文本真正变化时 worker 才 +1。
- ``documents.content_sha256``：当前版本规范化证据文本的有序指纹。重建内容
  未变则指纹相同、版本不变，确定性 chunk id 不变；内容变化才产生新版本。
- ``document_chunks.document_version`` / ``chunk_sha256``：每条引用固化的
  版本与规范化文本哈希。旧行保持 NULL（显式 ``legacy_unverified`` 兼容）。
- ``ix_document_chunks_document_version`` / ``ix_document_chunks_chunk_sha256``：
  按版本族回查与哈希回查。

所有 DDL 先 inspect 当前 schema，可重复执行；downgrade 只回收本迁移新增的
两列/两个索引，不触碰既有行与其它索引。
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "079_citation_integrity"
down_revision = "078_batch67_perf_indexes"
branch_labels = None
depends_on = None

DOCUMENTS = "documents"
CHUNKS = "document_chunks"

NEW_COLUMNS: tuple[tuple[str, str, sa.Column], ...] = (
    (
        DOCUMENTS,
        "version_seq",
        sa.Column(
            "version_seq",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("1"),
            comment="内容版本序（同文档族=document_id；内容变化才递增）",
        ),
    ),
    (
        DOCUMENTS,
        "content_sha256",
        sa.Column(
            "content_sha256",
            sa.String(64),
            nullable=True,
            comment="当前版本规范化证据文本指纹；旧文档为 NULL",
        ),
    ),
    (
        CHUNKS,
        "document_version",
        sa.Column(
            "document_version",
            sa.Integer(),
            nullable=True,
            comment="chunk 所属文档内容版本序；旧行为 NULL",
        ),
    ),
    (
        CHUNKS,
        "chunk_sha256",
        sa.Column(
            "chunk_sha256",
            sa.String(64),
            nullable=True,
            comment="规范化证据文本 SHA-256；旧行为 NULL",
        ),
    ),
)

NEW_INDEXES: tuple[tuple[str, str, list[str]], ...] = (
    (
        CHUNKS,
        "ix_document_chunks_document_version",
        ["document_id", "document_version"],
    ),
    (
        CHUNKS,
        "ix_document_chunks_chunk_sha256",
        ["chunk_sha256"],
    ),
)


def _tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def _column_names(table: str) -> set[str]:
    try:
        return {column["name"] for column in sa.inspect(op.get_bind()).get_columns(table)}
    except Exception:  # pragma: no cover — 方言不支持 introspection
        return set()


def _index_names(table: str) -> set[str]:
    try:
        return {index["name"] for index in sa.inspect(op.get_bind()).get_indexes(table)}
    except Exception:  # pragma: no cover — 方言不支持 introspection
        return set()


def upgrade() -> None:
    tables = _tables()
    for table, name, column in NEW_COLUMNS:
        if table in tables and name not in _column_names(table):
            op.add_column(table, column)
    for table, name, columns in NEW_INDEXES:
        if table in tables and name not in _index_names(table):
            op.create_index(name, table, list(columns))


def downgrade() -> None:
    tables = _tables()
    for table, name, _columns in reversed(NEW_INDEXES):
        if table in tables and name in _index_names(table):
            op.drop_index(name, table_name=table)
    for table, name, _column in reversed(NEW_COLUMNS):
        if table in tables and name in _column_names(table):
            op.drop_column(table, name)

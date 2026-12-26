"""DocIR 大纲树与分块空间锚点（Phase 2B-1）：迁移 089。

单 head ``088_kb_chunk_config`` → ``089_doc_ir_outline``，全部 DDL 先 inspect 再执行，
可重复 upgrade / downgrade：

- ``documents`` 新增可空 ``outline_json``（JSON）存储文档嵌套章节大纲树。
- ``document_chunks`` 新增可空 ``section_path``（String(500)）与 ``anchor_bboxes``（JSON）
  存储层级章节路径及归一化 PDF 行包围盒列表。

存量行保持 NULL，完全向后兼容；downgrade 仅回收本迁移新增的三列。
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "089_doc_ir_outline"
down_revision = "088_kb_chunk_config"
branch_labels = None
depends_on = None

DOC_TABLE = "documents"
CHUNK_TABLE = "document_chunks"


def _column_names(table_name: str) -> set[str]:
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table(table_name):
        return set()
    return {col["name"] for col in inspector.get_columns(table_name)}


def upgrade() -> None:
    doc_cols = _column_names(DOC_TABLE)
    if doc_cols and "outline_json" not in doc_cols:
        op.add_column(
            DOC_TABLE,
            sa.Column(
                "outline_json",
                sa.JSON(),
                nullable=True,
                comment="DocIR 文档大纲树 JSON；旧文档为 NULL",
            ),
        )

    chunk_cols = _column_names(CHUNK_TABLE)
    if chunk_cols and "section_path" not in chunk_cols:
        op.add_column(
            CHUNK_TABLE,
            sa.Column(
                "section_path",
                sa.String(500),
                nullable=True,
                comment="DocIR 层级章节路径；旧分块为 NULL",
            ),
        )
    if chunk_cols and "anchor_bboxes" not in chunk_cols:
        op.add_column(
            CHUNK_TABLE,
            sa.Column(
                "anchor_bboxes",
                sa.JSON(),
                nullable=True,
                comment="DocIR 归一化 PDF 行包围盒 JSON；非 PDF 或旧分块为 NULL",
            ),
        )


def downgrade() -> None:
    chunk_cols = _column_names(CHUNK_TABLE)
    if "anchor_bboxes" in chunk_cols:
        op.drop_column(CHUNK_TABLE, "anchor_bboxes")
    if "section_path" in chunk_cols:
        op.drop_column(CHUNK_TABLE, "section_path")

    doc_cols = _column_names(DOC_TABLE)
    if "outline_json" in doc_cols:
        op.drop_column(DOC_TABLE, "outline_json")

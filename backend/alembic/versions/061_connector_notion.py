"""Notion 页面连接器（批次二十九）：迁移 061。

本迁移**只**给 ``knowledge_sources`` 增加本批两列，幂等、单 head、MySQL 安全
downgrade（逐列判断存在性后只删本批两列）：

- ``notion_page_ids JSON NULL``：根页面 ID 列表（32 位小写十六进制；仅 notion 源）；
- ``notion_token_ciphertext TEXT NULL``：Fernet 加密的 integration token
  （明文永不入库；仅 notion 源）。

幂等 / 半应用：MySQL DDL 非事务，upgrade 先按列实际存在性判断，只补缺失列；
downgrade 同样只删本批两列，绝不触碰 ``knowledge_sources`` 的其它列/索引。
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "061_connector_notion"
down_revision = "060_connector_github"
branch_labels = None
depends_on = None

TABLE = "knowledge_sources"
NOTION_PAGE_IDS = "notion_page_ids"
NOTION_TOKEN_CIPHERTEXT = "notion_token_ciphertext"


def _tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def _columns() -> set[str]:
    return {column["name"] for column in sa.inspect(op.get_bind()).get_columns(TABLE)}


def upgrade() -> None:
    if TABLE not in _tables():
        return

    columns = _columns()
    if NOTION_PAGE_IDS not in columns:
        op.add_column(
            TABLE,
            sa.Column(
                NOTION_PAGE_IDS,
                sa.JSON(),
                nullable=True,
                comment="Notion 根页面 ID 列表（32 位小写十六进制；批次二十九）",
            ),
        )

    columns = _columns()
    if NOTION_TOKEN_CIPHERTEXT not in columns:
        op.add_column(
            TABLE,
            sa.Column(
                NOTION_TOKEN_CIPHERTEXT,
                sa.Text(),
                nullable=True,
                comment="Fernet 加密的 Notion integration token（明文永不入库；批次二十九）",
            ),
        )


def downgrade() -> None:
    if TABLE not in _tables():
        return

    for column in (NOTION_TOKEN_CIPHERTEXT, NOTION_PAGE_IDS):
        if column in _columns():
            op.drop_column(TABLE, column)

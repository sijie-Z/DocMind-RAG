"""URL/网站连接器（批次二十 MVP）——两张表。

- ``knowledge_sources``：组织内定时抓取配置（URL JSON 列表 + 间隔 + 启停）；
- ``knowledge_source_items``：每 URL 的增量游标（ETag/Last-Modified/sha256）、
  最近生成的文档与最近错误；``(source_id, url_hash)`` 唯一，``url_hash`` 是
  normalized_url 的 sha256（MySQL utf8mb4_unicode_ci 下列名唯一键大小写不敏感，
  /Page 与 /page 会被 1062 误拒，故唯一键落在十六进制摘要上）。

幂等 / MySQL 安全 downgrade（与 047/048/050/051 先例一致）：

- MySQL DDL 非事务：upgrade 按表实际存在性逐表探测，半应用状态可重复执行；
  索引/唯一键随 ``create_table`` 内联创建，避免「表已建、索引未建」的
  不可重入窗口；
- downgrade 只按逆序 drop 本迁移创建的表（先 items 后 sources），不逐条
  drop_index（MySQL 1553）；表不存在则跳过；
- 组织/KB/用户删除保护由 FK ``ON DELETE CASCADE`` 承担；``document_id``
  **不建外键**（文档删除后数据源仍需保留 URL 的抓取游标，见模型说明）。
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "052_knowledge_sources"
down_revision = "051_organization_sso"
branch_labels = None
depends_on = None

SOURCES = "knowledge_sources"
ITEMS = "knowledge_source_items"


def _tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def upgrade() -> None:
    existing = _tables()

    if SOURCES not in existing:
        op.create_table(
            SOURCES,
            sa.Column("id", sa.String(length=36), nullable=False),
            sa.Column("organization_id", sa.Integer(), nullable=False),
            sa.Column("knowledge_base_id", sa.String(length=36), nullable=False),
            sa.Column("name", sa.String(length=200), nullable=False),
            sa.Column("urls", sa.JSON(), nullable=False),
            sa.Column(
                "interval_minutes",
                sa.Integer(),
                nullable=False,
                server_default=sa.text("60"),
            ),
            sa.Column(
                "enabled",
                sa.Boolean(),
                nullable=False,
                server_default=sa.text("1"),
            ),
            sa.Column("created_by", sa.Integer(), nullable=False),
            sa.Column("next_sync_at", sa.DateTime(), nullable=True),
            sa.Column("last_synced_at", sa.DateTime(), nullable=True),
            sa.Column("last_status", sa.String(length=20), nullable=True),
            sa.Column("last_error", sa.Text(), nullable=True),
            sa.Column(
                "created_at",
                sa.DateTime(),
                nullable=False,
                server_default=sa.func.now(),
            ),
            sa.Column("updated_at", sa.DateTime(), nullable=True),
            sa.ForeignKeyConstraint(
                ["organization_id"],
                ["organizations.id"],
                name="fk_knowledge_sources_organization",
                ondelete="CASCADE",
            ),
            sa.ForeignKeyConstraint(
                ["knowledge_base_id"],
                ["knowledge_bases.id"],
                name="fk_knowledge_sources_knowledge_base",
                ondelete="CASCADE",
            ),
            sa.ForeignKeyConstraint(
                ["created_by"],
                ["users.id"],
                name="fk_knowledge_sources_created_by",
                ondelete="CASCADE",
            ),
            sa.PrimaryKeyConstraint("id"),
            sa.Index("ix_knowledge_sources_organization_id", "organization_id"),
            sa.Index("ix_knowledge_sources_knowledge_base_id", "knowledge_base_id"),
            sa.Index("ix_knowledge_sources_created_by", "created_by"),
            sa.Index("ix_knowledge_sources_next_sync_at", "next_sync_at"),
            sa.Index("ix_knowledge_sources_org_kb", "organization_id", "knowledge_base_id"),
            sa.Index("ix_knowledge_sources_due", "enabled", "next_sync_at"),
            comment="URL/网站连接器数据源（组织内定时增量抓取）",
        )

    if ITEMS not in existing:
        op.create_table(
            ITEMS,
            sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
            sa.Column("source_id", sa.String(length=36), nullable=False),
            sa.Column("normalized_url", sa.String(length=700), nullable=False),
            sa.Column("url_hash", sa.String(length=64), nullable=False),
            sa.Column("etag", sa.String(length=255), nullable=True),
            sa.Column("last_modified", sa.String(length=128), nullable=True),
            sa.Column("content_sha256", sa.String(length=64), nullable=True),
            sa.Column("document_id", sa.String(length=36), nullable=True),
            sa.Column(
                "status",
                sa.String(length=20),
                nullable=False,
                server_default=sa.text("'active'"),
            ),
            sa.Column("error", sa.String(length=500), nullable=True),
            sa.Column("last_fetched_at", sa.DateTime(), nullable=True),
            sa.Column(
                "created_at",
                sa.DateTime(),
                nullable=False,
                server_default=sa.func.now(),
            ),
            sa.Column("updated_at", sa.DateTime(), nullable=True),
            sa.ForeignKeyConstraint(
                ["source_id"],
                [f"{SOURCES}.id"],
                name="fk_knowledge_source_items_source",
                ondelete="CASCADE",
            ),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint(
                "source_id",
                "url_hash",
                name="uq_knowledge_source_items_source_hash",
            ),
            sa.Index("ix_knowledge_source_items_source_id", "source_id"),
            sa.Index("ix_knowledge_source_items_document_id", "document_id"),
            sa.Index("ix_knowledge_source_items_source_status", "source_id", "status"),
            comment="数据源 URL 的增量抓取状态（ETag/sha256/最近文档）",
        )


def downgrade() -> None:
    # 逆序：先删依赖表 items，再删被引用的 sources；不存在则跳过（幂等）。
    existing = _tables()
    if ITEMS in existing:
        op.drop_table(ITEMS)
    if SOURCES in existing:
        op.drop_table(SOURCES)

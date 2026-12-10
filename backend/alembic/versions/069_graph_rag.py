"""GraphRAG 图谱真源表（批次五十四）：迁移 069。

在 068 之后新增三张组织级图谱表，DB 为真源、Redis 仅保留读缓存：

- ``graph_entities``：唯一 ``(organization_id, normalized_name, entity_type)``
  ——同名不同类型不合并；``aliases`` JSON 保存别名。
- ``graph_entity_mentions``：实体在真实 chunk 中的出现，``quote`` +
  ``confidence`` 是证据；唯一 ``(entity_id, chunk_id)`` 保证重复摄入幂等；
  索引 ``(organization_id, document_id)`` / ``(organization_id, chunk_id)``
  支撑按文档重建与按 chunk 取回。
- ``graph_relations``：有证据 mention 的关系边，唯一
  ``(organization_id, source_entity_id, target_entity_id, relation_type)``
  防止重复边；按源/目标实体建索引供 1–2 跳 BFS。

MySQL DDL 不支持事务回滚（隐式提交），upgrade / downgrade 都按表/索引的
实际存在性判断，重复执行安全；downgrade 只删除本迁移创建的表，绝不触碰
其它表/存量数据。旧 Redis 键 ``rag:graph:{org}`` 不在此迁移中删除（保留
TTL 兼容）。
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "069_graph_rag"
down_revision = "068_workflow_versions"
branch_labels = None
depends_on = None

ENTITIES = "graph_entities"
MENTIONS = "graph_entity_mentions"
RELATIONS = "graph_relations"
ORGANIZATIONS = "organizations"

ENTITY_INDEXES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("ix_graph_entities_org_type", ("organization_id", "entity_type")),
)
MENTION_INDEXES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("ix_graph_mentions_org_document", ("organization_id", "document_id")),
    ("ix_graph_mentions_org_chunk", ("organization_id", "chunk_id")),
)
RELATION_INDEXES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("ix_graph_relations_org_source", ("organization_id", "source_entity_id")),
    ("ix_graph_relations_org_target", ("organization_id", "target_entity_id")),
)


def _tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def _columns(table: str) -> set[str]:
    return {column["name"] for column in sa.inspect(op.get_bind()).get_columns(table)}


def _index_names(table: str) -> set[str]:
    return {index["name"] for index in sa.inspect(op.get_bind()).get_indexes(table)}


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

    if ENTITIES not in existing_tables:
        op.create_table(
            ENTITIES,
            sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
            sa.Column("organization_id", sa.Integer(), nullable=False),
            sa.Column("canonical_name", sa.String(length=255), nullable=False),
            sa.Column("normalized_name", sa.String(length=255), nullable=False),
            sa.Column("entity_type", sa.String(length=32), nullable=False),
            sa.Column("aliases", sa.JSON(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.ForeignKeyConstraint(
                ["organization_id"],
                [f"{ORGANIZATIONS}.id"],
                name="fk_graph_entities_organization",
            ),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint(
                "organization_id",
                "normalized_name",
                "entity_type",
                name="uq_graph_entities_org_name_type",
            ),
            sa.Index("ix_graph_entities_org_type", "organization_id", "entity_type"),
            comment="GraphRAG 实体（组织内规范化名 + 类型唯一）",
        )
    _ensure_indexes(ENTITIES, ENTITY_INDEXES)

    # 半应用（表在、索引缺）时补索引；表不在则先建。
    existing_tables = _tables()
    if MENTIONS not in existing_tables:
        op.create_table(
            MENTIONS,
            sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
            sa.Column("entity_id", sa.Integer(), nullable=False),
            sa.Column("organization_id", sa.Integer(), nullable=False),
            sa.Column("document_id", sa.String(length=36), nullable=False),
            sa.Column("chunk_id", sa.String(length=36), nullable=False),
            sa.Column("quote", sa.Text(), nullable=False),
            sa.Column("confidence", sa.Float(), nullable=False),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.ForeignKeyConstraint(
                ["entity_id"],
                [f"{ENTITIES}.id"],
                name="fk_graph_mentions_entity",
                ondelete="CASCADE",
            ),
            sa.ForeignKeyConstraint(
                ["organization_id"],
                [f"{ORGANIZATIONS}.id"],
                name="fk_graph_mentions_organization",
            ),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint(
                "entity_id",
                "chunk_id",
                name="uq_graph_entity_mentions_entity_chunk",
            ),
            sa.Index("ix_graph_mentions_org_document", "organization_id", "document_id"),
            sa.Index("ix_graph_mentions_org_chunk", "organization_id", "chunk_id"),
            comment="实体出现证据（quote/confidence，指向真实 chunk）",
        )
    _ensure_indexes(MENTIONS, MENTION_INDEXES)

    existing_tables = _tables()
    if RELATIONS not in existing_tables:
        op.create_table(
            RELATIONS,
            sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
            sa.Column("organization_id", sa.Integer(), nullable=False),
            sa.Column("source_entity_id", sa.Integer(), nullable=False),
            sa.Column("target_entity_id", sa.Integer(), nullable=False),
            sa.Column("relation_type", sa.String(length=64), nullable=False),
            sa.Column("weight", sa.Float(), nullable=False),
            sa.Column("evidence_mention_id", sa.Integer(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.ForeignKeyConstraint(
                ["organization_id"],
                [f"{ORGANIZATIONS}.id"],
                name="fk_graph_relations_organization",
            ),
            sa.ForeignKeyConstraint(
                ["source_entity_id"],
                [f"{ENTITIES}.id"],
                name="fk_graph_relations_source_entity",
                ondelete="CASCADE",
            ),
            sa.ForeignKeyConstraint(
                ["target_entity_id"],
                [f"{ENTITIES}.id"],
                name="fk_graph_relations_target_entity",
                ondelete="CASCADE",
            ),
            sa.ForeignKeyConstraint(
                ["evidence_mention_id"],
                [f"{MENTIONS}.id"],
                name="fk_graph_relations_evidence_mention",
                ondelete="SET NULL",
            ),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint(
                "organization_id",
                "source_entity_id",
                "target_entity_id",
                "relation_type",
                name="uq_graph_relations_org_edge",
            ),
            sa.Index("ix_graph_relations_org_source", "organization_id", "source_entity_id"),
            sa.Index("ix_graph_relations_org_target", "organization_id", "target_entity_id"),
            comment="实体关系边（必须有证据 mention）",
        )
    _ensure_indexes(RELATIONS, RELATION_INDEXES)


def downgrade() -> None:
    # 先删关系（引用 mentions），再删 mentions（引用 entities），最后删实体表。
    existing = _tables()
    if RELATIONS in existing:
        op.drop_table(RELATIONS)
    if MENTIONS in existing:
        op.drop_table(MENTIONS)
    if ENTITIES in existing:
        op.drop_table(ENTITIES)

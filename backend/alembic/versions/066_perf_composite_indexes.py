"""性能优化：高频列表查询的复合索引（批次四十九）：迁移 066。

本迁移**只**创建 6 个复合索引，不新增表 / 列 / 约束，也不重复单列索引
（``ix_documents_organization_id`` / ``ix_chat_sessions_user_id`` /
``ix_chat_messages_session_id`` / ``ix_agent_tasks_user_id`` /
``ix_document_chunks_document_id`` 已由 001/005 迁移创建）：

- ``ix_documents_org_created``（``documents (organization_id, created_at)``）：
  组织内文档列表按时间排序 / 时间范围过滤；
- ``ix_chat_sessions_user_updated``（``chat_sessions (user_id, updated_at)``）：
  ``/chat/conversations`` 与 ``/agent/sessions`` 的「本人会话按最近更新倒序」；
- ``ix_chat_messages_session_created``（``chat_messages (session_id, created_at)``）：
  会话消息按时间读取 / 取最后一条（0 号消息与分页）；
- ``ix_agent_tasks_user_org_created``（``agent_tasks (user_id, organization_id, created_at)``）：
  任务列表的「本人 + 组织」范围按创建时间排序；
- ``ix_user_activity_logs_created_at``（``user_activity_logs (created_at)``）：
  审计日志按时间范围导出 / 排序；
- ``ix_document_chunks_document_chunk_index``（``document_chunks (document_id, chunk_index)``）：
  按文档取分块并按序拼装。

MySQL DDL 不支持事务回滚（隐式提交），半应用状态是现实风险：upgrade /
downgrade 都按表上**实际存在的索引名**判断（``sa.inspect(...).get_indexes``），
重复执行安全；downgrade 只删本迁移创建的 6 个索引，绝不触碰其它索引。
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "066_perf_composite_indexes"
down_revision = "065_public_kb_analytics"
branch_labels = None
depends_on = None

# (索引名, 表名, 列顺序) —— 顺序即索引最左前缀语义，改动需同步性能测试。
INDEXES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("ix_documents_org_created", "documents", ("organization_id", "created_at")),
    ("ix_chat_sessions_user_updated", "chat_sessions", ("user_id", "updated_at")),
    ("ix_chat_messages_session_created", "chat_messages", ("session_id", "created_at")),
    (
        "ix_agent_tasks_user_org_created",
        "agent_tasks",
        ("user_id", "organization_id", "created_at"),
    ),
    ("ix_user_activity_logs_created_at", "user_activity_logs", ("created_at",)),
    (
        "ix_document_chunks_document_chunk_index",
        "document_chunks",
        ("document_id", "chunk_index"),
    ),
)


def _existing_index_names(table: str) -> set[str]:
    return {index["name"] for index in sa.inspect(op.get_bind()).get_indexes(table)}


def upgrade() -> None:
    for name, table, columns in INDEXES:
        if name in _existing_index_names(table):
            continue
        op.create_index(name, table, list(columns))


def downgrade() -> None:
    for name, table, _columns in INDEXES:
        if name not in _existing_index_names(table):
            continue
        op.drop_index(name, table_name=table)

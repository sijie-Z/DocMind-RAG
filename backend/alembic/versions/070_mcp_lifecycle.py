"""出站 MCP 生命周期与审计（批次五十五）：迁移 070。

本迁移创建四张表（三张业务表 + 一次性导入标记表），幂等、单 head、MySQL 安全 downgrade：

- ``mcp_server_configs``：平台全局（organization_id NULL）/组织私有 server。
  ``scope_key`` 是 ``COALESCE(organization_id, 0)`` 的 VIRTUAL 生成列
  （MySQL 不允许 STORED 生成列基列的外键带 ON DELETE CASCADE；VIRTUAL 可建
  唯一索引且保留级联），``(scope_key, name)`` 唯一——直接对可空 organization_id
  建 UNIQUE 在 MySQL
  下允许多个 NULL，全局同名 server 会重复。``headers_encrypted`` /
  ``env_encrypted`` 只存 Fernet 密文。
- ``mcp_org_enablements``：组织收窄策略（enabled / tool_allowlist），
  ``(organization_id, server_id)`` 唯一，组织/ server 删除级联。
- ``mcp_config_meta``：生命周期元数据（旧 JSON 一次性导入标记）。
- ``mcp_outbound_audit``：出站调用有界审计（server/tool/status/latency/
  error_code），``server_id`` SET NULL 保留历史；索引
  ``(organization_id, created_at)`` / ``(server_id, created_at)`` / ``created_at``。

MySQL DDL 非事务：upgrade 逐表判断存在性，索引缺失单独补建；downgrade 只删
本迁移创建的四张表（先审计、再 enablement、最后 config），绝不触碰其它表。
旧 ``backend/mcp_servers.json`` 不在此迁移中删除——一次性导入由应用层完成。
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "070_mcp_lifecycle"
down_revision = "069_graph_rag"
branch_labels = None
depends_on = None

CONFIGS = "mcp_server_configs"
ENABLEMENTS = "mcp_org_enablements"
AUDIT = "mcp_outbound_audit"
META = "mcp_config_meta"

CONFIG_INDEXES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("ix_mcp_server_configs_org_enabled", ("organization_id", "enabled")),
)
ENABLEMENT_INDEXES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("ix_mcp_org_enablements_server", ("server_id",)),
)
AUDIT_INDEXES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("ix_mcp_outbound_audit_org_created", ("organization_id", "created_at")),
    ("ix_mcp_outbound_audit_server_created", ("server_id", "created_at")),
    ("ix_mcp_outbound_audit_created", ("created_at",)),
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

    if CONFIGS not in existing_tables:
        op.create_table(
            CONFIGS,
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column(
                "organization_id",
                sa.Integer(),
                sa.ForeignKey("organizations.id", ondelete="CASCADE"),
                nullable=True,
                comment="所属组织；NULL = 平台全局（组织删除级联清理私有 server）",
            ),
            sa.Column(
                "scope_key",
                sa.Integer(),
                # VIRTUAL：MySQL 不允许“STORED 生成列基列”的外键带 CASCADE；
                # VIRTUAL 可建唯一索引并保留 organization_id 的级联语义。
                sa.Computed("COALESCE(organization_id, 0)", persisted=False),
                nullable=False,
                comment="生成列：COALESCE(organization_id, 0)，NULL 安全唯一约束",
            ),
            sa.Column(
                "name", sa.String(length=100), nullable=False, comment="server 名（同 scope 唯一）"
            ),
            sa.Column(
                "transport",
                sa.String(length=16),
                nullable=False,
                server_default="http",
                comment="stdio/http/sse",
            ),
            sa.Column(
                "url",
                sa.String(length=2048),
                nullable=True,
                comment="http/sse 端点（https 默认，http 仅开发开关）",
            ),
            sa.Column("command", sa.String(length=255), nullable=True, comment="stdio 命令"),
            sa.Column("args", sa.Text(), nullable=True, comment="stdio 参数 JSON 数组"),
            sa.Column("cwd", sa.String(length=1024), nullable=True, comment="stdio 工作目录"),
            sa.Column(
                "headers_encrypted",
                sa.Text(),
                nullable=True,
                comment="HTTP headers JSON 的 Fernet 密文",
            ),
            sa.Column(
                "env_encrypted",
                sa.Text(),
                nullable=True,
                comment="stdio env JSON 的 Fernet 密文",
            ),
            sa.Column(
                "description",
                sa.String(length=500),
                nullable=False,
                server_default="",
                comment="展示说明",
            ),
            sa.Column(
                "enabled",
                sa.Boolean(),
                nullable=False,
                server_default=sa.text("0"),
                comment="平台/组织是否启用（组织策略只能收窄）",
            ),
            sa.Column(
                "allow_private_network",
                sa.Boolean(),
                nullable=False,
                server_default=sa.text("0"),
                comment="SSRF 私网豁免（仅平台管理员）",
            ),
            sa.Column(
                "verify_tls",
                sa.Boolean(),
                nullable=False,
                server_default=sa.text("1"),
                comment="TLS 证书校验（默认开）",
            ),
            sa.Column(
                "timeout",
                sa.Integer(),
                nullable=False,
                server_default="30",
                comment="单次请求超时秒",
            ),
            sa.Column(
                "rate_limit",
                sa.Integer(),
                nullable=False,
                server_default="10",
                comment="每工具 QPS 上限",
            ),
            sa.Column(
                "created_by",
                sa.Integer(),
                sa.ForeignKey("users.id", ondelete="SET NULL"),
                nullable=True,
                comment="创建者（用户删除置 NULL）",
            ),
            sa.Column(
                "created_at",
                sa.DateTime(),
                nullable=False,
                server_default=sa.func.now(),
                comment="创建时间（UTC）",
            ),
            sa.Column("updated_at", sa.DateTime(), nullable=True, comment="最后更新时间（UTC）"),
            sa.UniqueConstraint("scope_key", "name", name="uq_mcp_server_configs_scope_name"),
        )
    _ensure_indexes(CONFIGS, CONFIG_INDEXES)

    if ENABLEMENTS not in existing_tables:
        op.create_table(
            ENABLEMENTS,
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column(
                "organization_id",
                sa.Integer(),
                sa.ForeignKey("organizations.id", ondelete="CASCADE"),
                nullable=False,
                comment="组织（删除级联清理策略）",
            ),
            sa.Column(
                "server_id",
                sa.Integer(),
                sa.ForeignKey(f"{CONFIGS}.id", ondelete="CASCADE"),
                nullable=False,
                comment="目标 server（删除级联清理策略）",
            ),
            sa.Column(
                "enabled",
                sa.Boolean(),
                nullable=False,
                server_default=sa.text("1"),
                comment="组织是否启用（不能覆盖平台禁用）",
            ),
            sa.Column(
                "tool_allowlist",
                sa.Text(),
                nullable=True,
                comment="工具名 JSON 数组；NULL = 全部（只能收窄）",
            ),
            sa.Column(
                "updated_by",
                sa.Integer(),
                sa.ForeignKey("users.id", ondelete="SET NULL"),
                nullable=True,
                comment="最后更新者（用户删除置 NULL）",
            ),
            sa.Column("updated_at", sa.DateTime(), nullable=True, comment="最后更新时间（UTC）"),
            sa.UniqueConstraint(
                "organization_id", "server_id", name="uq_mcp_org_enablements_org_server"
            ),
        )
    _ensure_indexes(ENABLEMENTS, ENABLEMENT_INDEXES)

    if AUDIT not in existing_tables:
        op.create_table(
            AUDIT,
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column(
                "organization_id",
                sa.Integer(),
                nullable=True,
                comment="调用上下文组织；NULL = 平台上下文（只有平台管理员可查）",
            ),
            sa.Column(
                "server_id",
                sa.Integer(),
                sa.ForeignKey(f"{CONFIGS}.id", ondelete="SET NULL"),
                nullable=True,
                comment="server id（删除后 SET NULL，审计保留）",
            ),
            sa.Column(
                "server_name", sa.String(length=100), nullable=True, comment="冗余 server 名"
            ),
            sa.Column("tool_name", sa.String(length=200), nullable=False, comment="MCP 工具名"),
            sa.Column(
                "status",
                sa.String(length=20),
                nullable=False,
                comment="success/error/timeout/unreachable/validation_error",
            ),
            sa.Column(
                "latency_ms",
                sa.Integer(),
                nullable=False,
                server_default=sa.text("0"),
                comment="调用耗时毫秒",
            ),
            sa.Column(
                "error_code",
                sa.String(length=64),
                nullable=True,
                comment="稳定错误码（不含错误正文）",
            ),
            sa.Column(
                "created_at",
                sa.DateTime(),
                nullable=False,
                server_default=sa.func.now(),
                comment="创建时间（UTC）",
            ),
        )
    _ensure_indexes(AUDIT, AUDIT_INDEXES)

    if META not in existing_tables:
        op.create_table(
            META,
            sa.Column("key", sa.String(length=100), primary_key=True),
            sa.Column("value", sa.Text(), nullable=True, comment="元数据值"),
            sa.Column("updated_at", sa.DateTime(), nullable=True, comment="最后更新时间（UTC）"),
        )

    # F1 防御：组织私有行不得携带平台级私网豁免/关闭 TLS（半应用/重复执行安全）。
    if CONFIGS in _tables():
        op.execute(
            sa.text(
                f"UPDATE {CONFIGS} SET allow_private_network = 0, verify_tls = 1 "
                "WHERE organization_id IS NOT NULL"
            )
        )


def downgrade() -> None:
    tables = _tables()
    if META in tables:
        op.drop_table(META)
    if AUDIT in tables:
        op.drop_table(AUDIT)
    if ENABLEMENTS in tables:
        op.drop_table(ENABLEMENTS)
    if CONFIGS in tables:
        op.drop_table(CONFIGS)

"""Sitemap 网站连接器（批次二十三）：source_type 与 sitemap_url。

在 ``knowledge_sources`` 追加两列（旧行回填为 url 源）：

- ``source_type`` VARCHAR(20) NOT NULL DEFAULT 'url'：闭集 ``url`` / ``sitemap``；
  创建后不可变（服务层校验）。存量行升级后即为 ``url``，无需手工回填。
- ``sitemap_url`` VARCHAR(2048) NULL：仅 sitemap 源使用；url 源保持 NULL。

``urls`` 列保留：url 源仍是用户配置的 URL 列表；sitemap 源的条目全部来自
发现，``urls`` 固定为空数组（仍满足 NOT NULL）。

设计口径（与 047/048/051/052/053/054 先例一致）：

- MySQL DDL 非事务：upgrade/downgrade 均按列实际存在性幂等执行；
- ``source_type`` 带 ``server_default 'url'``：存量行升级后立即满足 NOT NULL，
  同时显式 UPDATE 覆盖半应用/历史脏值（WHERE source_type IS NULL）；
- downgrade 只删除本迁移追加的两列，不触碰 052/054 既有列/索引/约束。
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "055_connector_sitemap"
down_revision = "054_connector_ops"
branch_labels = None
depends_on = None

SOURCES = "knowledge_sources"

_COLUMNS = (
    (
        "source_type",
        lambda: sa.Column(
            "source_type",
            sa.String(length=20),
            nullable=False,
            server_default="url",
            comment="数据源类型：url/sitemap（创建后不可变）",
        ),
    ),
    (
        "sitemap_url",
        lambda: sa.Column(
            "sitemap_url",
            sa.String(length=2048),
            nullable=True,
            comment="sitemap 入口 URL（仅 sitemap 源）",
        ),
    ),
)


def _columns(table: str) -> set[str]:
    inspector = sa.inspect(op.get_bind())
    if table not in set(inspector.get_table_names()):
        return set()
    return {column["name"] for column in inspector.get_columns(table)}


def upgrade() -> None:
    for name, factory in _COLUMNS:
        if name not in _columns(SOURCES):
            op.add_column(SOURCES, factory())
    # 半应用/历史脏值兜底：确保所有存量行都有闭集内的 source_type。
    if "source_type" in _columns(SOURCES):
        op.get_bind().execute(
            sa.text(f"UPDATE {SOURCES} SET source_type = 'url' WHERE source_type IS NULL")
        )


def downgrade() -> None:
    for name, _factory in reversed(_COLUMNS):
        if name in _columns(SOURCES):
            op.drop_column(SOURCES, name)

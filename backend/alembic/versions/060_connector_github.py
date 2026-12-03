"""GitHub 仓库文档连接器（批次二十八）：迁移 060。

本迁移**只**给 ``knowledge_sources`` 增加本批四列，幂等、单 head、MySQL 安全
downgrade（逐列判断存在性后只删本批四列）：

- ``github_repo VARCHAR(200) NULL``：``owner/name``（仅 github 源）；
- ``github_branch VARCHAR(100) NULL``：分支/ref，服务层补默认 ``main``；
- ``github_paths JSON NULL``：允许导入的路径前缀列表（NULL/空 = 全仓库）；
- ``github_token_ciphertext TEXT NULL``：Fernet 加密的 PAT（明文永不入库）。

幂等 / 半应用：MySQL DDL 非事务，upgrade 先按列实际存在性判断，只补缺失列；
downgrade 同样只删本批四列，绝不触碰 ``knowledge_sources`` 的其它列/索引。
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "060_connector_github"
down_revision = "059_connector_sync_alerts"
branch_labels = None
depends_on = None

TABLE = "knowledge_sources"
GITHUB_REPO = "github_repo"
GITHUB_BRANCH = "github_branch"
GITHUB_PATHS = "github_paths"
GITHUB_TOKEN_CIPHERTEXT = "github_token_ciphertext"


def _tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def _columns() -> set[str]:
    return {column["name"] for column in sa.inspect(op.get_bind()).get_columns(TABLE)}


def upgrade() -> None:
    if TABLE not in _tables():
        return

    columns = _columns()
    if GITHUB_REPO not in columns:
        op.add_column(
            TABLE,
            sa.Column(
                GITHUB_REPO,
                sa.String(length=200),
                nullable=True,
                comment="GitHub 仓库 owner/name（批次二十八）",
            ),
        )

    columns = _columns()
    if GITHUB_BRANCH not in columns:
        op.add_column(
            TABLE,
            sa.Column(
                GITHUB_BRANCH,
                sa.String(length=100),
                nullable=True,
                comment="GitHub 分支/ref（默认 main；批次二十八）",
            ),
        )

    columns = _columns()
    if GITHUB_PATHS not in columns:
        op.add_column(
            TABLE,
            sa.Column(
                GITHUB_PATHS,
                sa.JSON(),
                nullable=True,
                comment="允许导入的路径前缀列表（NULL/空=全仓库；批次二十八）",
            ),
        )

    columns = _columns()
    if GITHUB_TOKEN_CIPHERTEXT not in columns:
        op.add_column(
            TABLE,
            sa.Column(
                GITHUB_TOKEN_CIPHERTEXT,
                sa.Text(),
                nullable=True,
                comment="Fernet 加密的 GitHub PAT（明文永不入库；批次二十八）",
            ),
        )


def downgrade() -> None:
    if TABLE not in _tables():
        return

    for column in (
        GITHUB_TOKEN_CIPHERTEXT,
        GITHUB_PATHS,
        GITHUB_BRANCH,
        GITHUB_REPO,
    ):
        if column in _columns():
            op.drop_column(TABLE, column)

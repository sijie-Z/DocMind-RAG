"""S3 / MinIO 对象存储连接器（批次三十）：迁移 062。

本迁移**只**给 ``knowledge_sources`` 增加本批六列，幂等、单 head、MySQL 安全
downgrade（逐列判断存在性后只删本批六列）：

- ``s3_endpoint VARCHAR(500) NULL``：http/https endpoint（不含 userinfo/query/fragment）；
- ``s3_bucket VARCHAR(255) NULL``：bucket 名（3–63 位小写 DNS 风格）；
- ``s3_prefix VARCHAR(500) NULL``：对象键前缀（可空）；
- ``s3_region VARCHAR(64) NULL``：区域（可空；S3 兼容存储通常忽略）；
- ``s3_access_key_ciphertext TEXT NULL``：Fernet 加密的 access key（明文永不入库）；
- ``s3_secret_key_ciphertext TEXT NULL``：Fernet 加密的 secret key（明文永不入库）。

幂等 / 半应用：MySQL DDL 非事务，upgrade 先按列实际存在性判断，只补缺失列；
downgrade 同样只删本批六列，绝不触碰 ``knowledge_sources`` 的其它列/索引。
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "062_connector_s3"
down_revision = "061_connector_notion"
branch_labels = None
depends_on = None

TABLE = "knowledge_sources"
S3_ENDPOINT = "s3_endpoint"
S3_BUCKET = "s3_bucket"
S3_PREFIX = "s3_prefix"
S3_REGION = "s3_region"
S3_ACCESS_KEY_CIPHERTEXT = "s3_access_key_ciphertext"
S3_SECRET_KEY_CIPHERTEXT = "s3_secret_key_ciphertext"

_COLUMNS = (
    (
        S3_ENDPOINT,
        sa.String(500),
        "S3 endpoint（http/https，不含 userinfo/query/fragment；批次三十）",
    ),
    (S3_BUCKET, sa.String(255), "S3 bucket（3–63 位小写 DNS 风格；批次三十）"),
    (S3_PREFIX, sa.String(500), "S3 对象键前缀（可空；不含前导斜杠；批次三十）"),
    (S3_REGION, sa.String(64), "S3 区域（可空；批次三十）"),
    (
        S3_ACCESS_KEY_CIPHERTEXT,
        sa.Text(),
        "Fernet 加密的 S3 access key（明文永不入库；批次三十）",
    ),
    (
        S3_SECRET_KEY_CIPHERTEXT,
        sa.Text(),
        "Fernet 加密的 S3 secret key（明文永不入库；批次三十）",
    ),
)


def _tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def _columns() -> set[str]:
    return {column["name"] for column in sa.inspect(op.get_bind()).get_columns(TABLE)}


def upgrade() -> None:
    if TABLE not in _tables():
        return

    columns = _columns()
    for name, column_type, comment in _COLUMNS:
        if name in columns:
            continue
        op.add_column(
            TABLE,
            sa.Column(name, column_type, nullable=True, comment=comment),
        )
        columns.add(name)


def downgrade() -> None:
    if TABLE not in _tables():
        return

    for name, _column_type, _comment in reversed(_COLUMNS):
        if name in _columns():
            op.drop_column(TABLE, name)

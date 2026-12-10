"""check_schema 对生成列 / Identity 的列级门禁单测（批次五十五 CI 修复）。

真实 MySQL 的 information_schema 对生成列回显 ``EXTRA=VIRTUAL GENERATED`` /
``STORED GENERATED``，且生成列声明对象是 ``Computed``（表达式在 ``.sqltext``，
没有 ``.arg``）。此前 ``_expected_column_spec`` 直接访问 ``.arg``，070 的
VIRTUAL ``scope_key`` 让 migration-mysql job 抛 AttributeError。
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import sqlalchemy as sa
from sqlalchemy.dialects import mysql

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "check_schema.py"


def _load_check_schema():
    spec = importlib.util.spec_from_file_location("check_schema_generated_under_test", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _table() -> sa.Table:
    metadata = sa.MetaData()
    return sa.Table(
        "generated_probe",
        metadata,
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("organization_id", sa.Integer(), nullable=True),
        sa.Column(
            "scope_key",
            sa.Integer(),
            sa.Computed("COALESCE(organization_id, 0)", persisted=False),
            nullable=False,
        ),
        sa.Column(
            "stored_key",
            sa.Integer(),
            sa.Computed("COALESCE(organization_id, 0)", persisted=True),
            nullable=True,
        ),
        sa.Column("seq", sa.Integer(), sa.Identity(), nullable=False),
    )


def test_expected_column_spec_handles_computed_and_identity():
    mod = _load_check_schema()
    table = _table()
    dialect = mysql.dialect()

    scope = table.c.scope_key
    spec = mod._expected_column_spec(scope, table, dialect)
    assert spec == ("int", "NO", None, "VIRTUAL GENERATED")

    stored = table.c.stored_key
    spec = mod._expected_column_spec(stored, table, dialect)
    assert spec == ("int", "YES", None, "STORED GENERATED")

    # Identity 不是 DefaultClause（同样没有 .arg），不得抛 AttributeError。
    ident = table.c.seq
    spec = mod._expected_column_spec(ident, table, dialect)
    assert spec[2] is None
    assert "auto_increment" in spec[3]


def test_generated_expression_normalization_matches_mysql_display():
    mod = _load_check_schema()
    table = _table()
    expected = mod._expected_computed_expression(table.c.scope_key)
    assert expected == "coalesce(organization_id,0)"
    # MySQL information_schema 的回显形态（小写 + 反引号）。
    assert mod._normalize_generated_expression("coalesce(`organization_id`,0)") == expected
    # 普通列没有生成表达式。
    assert mod._expected_computed_expression(table.c.organization_id) is None

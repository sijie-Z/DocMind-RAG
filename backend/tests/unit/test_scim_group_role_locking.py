"""批次二十六：组→角色同步决策读必须是 MySQL 锁定读（current read）。

MySQL 默认 REPEATABLE READ 下，拿到组织行锁后的普通 SELECT 仍复用事务快照，
并发组变更会各自看到对方仍是管理员而双双降权。这里用 MySQL 方言编译四类
决策语句，断言都带 ``FOR UPDATE``；删除任一 ``with_for_update()`` 都会让本测试
失败。SQLite 方言忽略 FOR UPDATE，无法复现 RR 语义，因此并发正确性只能由
MySQL 集成环境验证；本测试守住代码层面的锁存在与回退风险。
"""

from __future__ import annotations

from sqlalchemy.dialects import mysql

from app.scim.group_roles import (
    _group_names_stmt,
    _org_admin_rows_stmt,
    _org_lock_stmt,
    _users_for_sync_stmt,
)


def _mysql_sql(statement) -> str:
    return str(statement.compile(dialect=mysql.dialect()))


def test_org_lock_is_a_mysql_locking_read():
    sql = _mysql_sql(_org_lock_stmt(organization_id=7))
    assert "FOR UPDATE" in sql.upper()


def test_group_membership_read_for_role_sync_locks_rows():
    sql = _mysql_sql(_group_names_stmt(organization_id=7, user_ids=[11, 12]))
    assert "FOR UPDATE" in sql.upper()


def test_org_admin_association_read_locks_rows():
    sql = _mysql_sql(_org_admin_rows_stmt(organization_id=7, role_id=3))
    assert "FOR UPDATE" in sql.upper()


def test_user_rows_for_role_decisions_lock_rows():
    sql = _mysql_sql(_users_for_sync_stmt(user_ids=[11, 12]))
    assert "FOR UPDATE" in sql.upper()

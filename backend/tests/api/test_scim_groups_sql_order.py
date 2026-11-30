"""批次二十六：主组织变更路径的 SQL 顺序回归（association 先于 users 行）。

组织转移、用户 PUT、update_user_admin 都必须在任何 users 列赋值之前完成
旧/新组织角色关联写入；否则 SQLAlchemy autoflush 会先发 UPDATE users，与
组→角色同步/组织转移的 成员→关联→用户 固定锁序相反。

通过 SQLAlchemy ``before_cursor_execute`` 记录真实发出的语句，断言所有
association DELETE/INSERT 都早于第一条 UPDATE users。顺序被回退时测试失败。
SQLite 足以验证语句顺序。
"""

from __future__ import annotations

from types import SimpleNamespace

from sqlalchemy import event

ASSOCIATION_PREFIXES = (
    "DELETE FROM USER_ORGANIZATION_ROLE_ASSOCIATION",
    "INSERT INTO USER_ORGANIZATION_ROLE_ASSOCIATION",
)


def _set_superuser(api) -> None:
    api.state.user = SimpleNamespace(
        id=99,
        username="root",
        organization_id=1,
        is_superuser=True,
        is_active=True,
        role="user",
    )


def _capture_statements(api):
    statements: list[str] = []

    def _listener(conn, cursor, statement, parameters, context, executemany):  # noqa: ARG001
        statements.append(" ".join(statement.split()))

    event.listen(api.engine.sync_engine, "before_cursor_execute", _listener)

    def _stop() -> None:
        event.remove(api.engine.sync_engine, "before_cursor_execute", _listener)

    return statements, _stop


def _assert_association_before_user_update(statements: list[str]) -> None:
    normalized = [statement.upper() for statement in statements]
    association_indexes = [
        index
        for index, statement in enumerate(normalized)
        if statement.startswith(ASSOCIATION_PREFIXES)
    ]
    user_update_indexes = [
        index for index, statement in enumerate(normalized) if statement.startswith("UPDATE USERS")
    ]
    assert association_indexes, f"no association statement captured: {statements}"
    assert user_update_indexes, f"no UPDATE users captured: {statements}"
    assert max(association_indexes) < min(user_update_indexes), (
        "role association must precede UPDATE users",
        association_indexes,
        user_update_indexes,
        statements,
    )


async def test_transfer_add_association_delete_precedes_user_update(scim_api):
    _set_superuser(scim_api)
    statements, stop = _capture_statements(scim_api)
    try:
        response = await scim_api.client.post("/api/v1/organizations/2/members/11")
    finally:
        stop()
    assert response.status_code == 200, response.text
    _assert_association_before_user_update(statements)


async def test_user_put_org_change_association_precedes_user_update(scim_api):
    _set_superuser(scim_api)
    statements, stop = _capture_statements(scim_api)
    try:
        response = await scim_api.client.put("/api/v1/users/11", json={"organization_ids": [2]})
    finally:
        stop()
    assert response.status_code == 200, response.text
    _assert_association_before_user_update(statements)


async def test_update_user_admin_fields_and_role_association_precede_user_update(scim_api):
    """email/status/role 同时修改：association INSERT 必须早于 UPDATE users。"""
    _set_superuser(scim_api)
    statements, stop = _capture_statements(scim_api)
    try:
        response = await scim_api.client.put(
            "/api/v1/users/11",
            json={
                "email": "member1-updated@example.com",
                "status": "inactive",
                "role": "admin",
            },
        )
    finally:
        stop()
    assert response.status_code == 200, response.text
    _assert_association_before_user_update(statements)

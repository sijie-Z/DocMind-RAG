"""批次四十九：审计导出不再水合全量 ORM 实体 / 触发 user 关系二次加载。

断言导出走一条列投影 + JOIN 的 SELECT，CSV 内容正确；旧实现
``select(UserActivityLog)`` 会水合实体并触发 ``user`` 关系的 selectin 查询。
"""

from __future__ import annotations

import csv
import io
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.models  # noqa: F401 — 注册全部表
from app.core.database import Base, get_db
from app.core.security import get_current_user
from app.models.user import User
from app.models.user_audit import UserActivityLog

EXPORT_URL = "/api/v1/users/audit-logs/export"


@pytest.fixture
async def db_env(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'audit_export.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        session.add(User(id=1, username="admin", email="admin@example.com", hashed_password="x"))
        for index in range(3):
            session.add(
                UserActivityLog(
                    user_id=1,
                    action=f"action_{index}",
                    target_type="document",
                    target_id=f"doc-{index}",
                    detail="detail",
                    ip_address="127.0.0.1",
                )
            )
        await session.commit()
    yield SimpleNamespace(engine=engine, factory=factory)
    await engine.dispose()


@pytest.fixture
def client(db_env):
    from app.main import app

    user = SimpleNamespace(id=1, organization_id=1, is_active=True, is_superuser=True)

    async def _override_db():
        async with db_env.factory() as session:
            yield session

    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_db] = _override_db
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.pop(get_current_user, None)
        app.dependency_overrides.pop(get_db, None)


def test_audit_export_single_column_join_select(client, db_env):
    statements: list[str] = []

    def _listener(conn, cursor, statement, parameters, context, executemany):  # noqa: ARG001
        statements.append(" ".join(statement.split()))

    event.listen(db_env.engine.sync_engine, "before_cursor_execute", _listener)
    try:
        response = client.get(EXPORT_URL)
    finally:
        event.remove(db_env.engine.sync_engine, "before_cursor_execute", _listener)

    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("text/csv")
    rows = list(csv.reader(io.StringIO(response.text)))
    assert rows[0][0] == "Time"
    assert len(rows) == 4, "3 条日志 + 表头"
    assert all(row[2] == "admin" for row in rows[1:])

    selects = [s for s in statements if s.lstrip().upper().startswith("SELECT")]
    assert len(selects) == 1, f"导出必须是单条 JOIN SELECT，实际 {selects}"
    assert "JOIN USERS" in selects[0].upper()

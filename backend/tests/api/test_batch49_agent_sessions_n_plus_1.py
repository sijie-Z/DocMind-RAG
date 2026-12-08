"""批次四十九：``/agent/sessions`` 消息计数的 N+1 回归。

旧实现按会话逐条 ``COUNT(ChatMessage.id)``，请求 SQL 数随会话数线性增长。
本用例用 SQLAlchemy ``before_cursor_execute`` 记录端点真实发出的 SELECT，
断言 1 个会话与 5 个会话的 SQL 条数相同（修复前 5 会话会多出 4 条）。

SQLite 足以验证语句形态与计数；鉴权走 dependency_overrides（tests/api 惯例）。
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.models  # noqa: F401 — 注册全部表，供 create_all
from app.core.database import Base, get_db
from app.core.security import get_current_user
from app.models.chat import ChatMessage, ChatSession, ChatSessionStatus, MessageType

USER_ID = 1
ORG_ID = 1
SESSIONS_URL = "/api/v1/agent/sessions"


@pytest.fixture
async def db_env(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'agent_sessions_n1.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    yield SimpleNamespace(engine=engine, factory=factory)
    await engine.dispose()


@pytest.fixture
def client(db_env):
    from app.main import app

    user = SimpleNamespace(id=USER_ID, organization_id=ORG_ID, is_active=True, is_superuser=False)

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


async def _seed_sessions(factory, start: int, count: int, messages_per_session: int = 2) -> None:
    async with factory() as db:
        for i in range(start, start + count):
            sid = f"sess-{i}"
            db.add(
                ChatSession(
                    id=sid,
                    user_id=USER_ID,
                    organization_id=ORG_ID,
                    title=f"会话 {i}",
                    status=ChatSessionStatus.ACTIVE,
                    root_session_id=sid,
                )
            )
            for seq in range(1, messages_per_session + 1):
                db.add(
                    ChatMessage(
                        id=f"msg-{i}-{seq}",
                        session_id=sid,
                        seq=seq,
                        content=f"消息 {seq}",
                        message_type=MessageType.USER,
                    )
                )
        await db.commit()


def _select_statements(engine, request):
    """执行 request()，返回 (响应, 期间发出的 SELECT 语句列表)。"""
    statements: list[str] = []

    def _listener(conn, cursor, statement, parameters, context, executemany):  # noqa: ARG001
        statements.append(" ".join(statement.split()))

    event.listen(engine.sync_engine, "before_cursor_execute", _listener)
    try:
        response = request()
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", _listener)
    selects = [s for s in statements if s.lstrip().upper().startswith("SELECT")]
    return response, selects


async def test_session_list_message_count_query_count_constant(client, db_env):
    await _seed_sessions(db_env.factory, 0, 1)

    response_one, selects_one = _select_statements(
        db_env.engine,
        lambda: client.get(SESSIONS_URL, params={"page": 1, "page_size": 100}),
    )
    assert response_one.status_code == 200, response_one.text
    body_one = response_one.json()
    assert body_one["data"]["total"] == 1
    assert [s["message_count"] for s in body_one["data"]["sessions"]] == [2]

    # 再加 4 个会话（共 5 个），每条 2 条消息。
    await _seed_sessions(db_env.factory, 1, 4)

    response_five, selects_five = _select_statements(
        db_env.engine,
        lambda: client.get(SESSIONS_URL, params={"page": 1, "page_size": 100}),
    )
    assert response_five.status_code == 200, response_five.text
    body_five = response_five.json()
    assert body_five["data"]["total"] == 5
    assert len(body_five["data"]["sessions"]) == 5
    assert [s["message_count"] for s in body_five["data"]["sessions"]] == [2] * 5

    # N+1 回归核心断言：SQL 条数不随会话数增长。
    assert len(selects_one) == len(selects_five), (
        "消息计数查询数随会话数增长（N+1 回归）",
        selects_one,
        selects_five,
    )
    # 1 个会话时也只有固定几条（总数 + 列表 + 一次分组计数），不逐条 COUNT。
    assert len(selects_one) <= 6, selects_one

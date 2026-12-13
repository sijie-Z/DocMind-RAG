"""批次七十七 P1：聊天历史 keyset 分页 + 单次附件 ACL 扫描。

审计：消息查询无 LIMIT；每条带 file_ids 的消息都重新执行一次组织级 ACL
扫描（100 条附件消息 ≈ 200 次查询）。

变异点：
- 移除 keyset/limit → 默认页返回全部 600 条（用例红）；
- 把 ACL 扫描移回逐消息 → 扫描次数 100（用例红）。
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock

import httpx
import pytest
from sqlalchemy import event, insert
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401 — 注册全部表
from app.core.database import Base
from app.models.chat import ChatMessage, ChatSession, MessageType
from app.models.document import Document, DocumentType
from app.models.organization import Organization
from app.models.user import User

pytestmark = pytest.mark.asyncio

CONVERSATION = "conv-b77"


def _make_user():
    user = MagicMock()
    user.id = 1
    user.username = "u1"
    user.organization_id = 1
    user.role = "user"
    user.is_superuser = False
    user.is_active = True
    user.token_organization_id = None
    return user


async def _factory() -> tuple:
    engine = create_async_engine(
        "sqlite+aiosqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    return engine, async_sessionmaker(engine, expire_on_commit=False)


async def _seed(factory, *, message_count: int, attachment_every: int | None = None) -> None:
    now = datetime(2026, 5, 1, tzinfo=UTC)
    async with factory() as s:
        s.add_all(
            [
                Organization(id=1, name="org", owner_id=1),
                User(
                    id=1,
                    username="u1",
                    email="u1@example.com",
                    hashed_password="x",
                    organization_id=1,
                    is_active=True,
                ),
                Document(
                    id="doc-1",
                    filename="one.pdf",
                    file_path="uploads/one.pdf",
                    file_size=1,
                    file_type=DocumentType.PDF,
                    title="one",
                    organization_id=1,
                    uploaded_by=1,
                ),
            ]
        )
        s.add(
            ChatSession(
                id=CONVERSATION,
                user_id=1,
                organization_id=1,
                title="history",
                settings={},
            )
        )
        await s.flush()
        rows = []
        for index in range(1, message_count + 1):
            meta = None
            if attachment_every and index % attachment_every == 0:
                meta = json.dumps({"file_ids": ["doc-1"]})
            rows.append(
                {
                    "id": f"msg-{index:04d}",
                    "session_id": CONVERSATION,
                    "seq": index,
                    "content": f"msg {index}",
                    "message_type": MessageType.USER,
                    "meta_data": meta,
                    "feedback": 0,
                    "created_at": now + timedelta(seconds=index),
                }
            )
        for start in range(0, len(rows), 500):
            await s.execute(insert(ChatMessage), rows[start : start + 500])
        await s.commit()


async def _call(factory, url: str, **params):
    from app.core.database import get_db
    from app.core.security import get_current_user
    from app.main import app

    async def _override_db():
        async with factory() as session:
            yield session

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_current_user] = _make_user
    try:
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.get(url, params=params)
    finally:
        app.dependency_overrides.clear()


async def test_history_is_keyset_paginated_newest_first_page():
    engine, factory = await _factory()
    statements: list[str] = []

    def _before(conn, cursor, statement, parameters, context, executemany):  # noqa: ANN001
        statements.append(statement)

    event.listen(engine.sync_engine, "before_cursor_execute", _before)
    try:
        await _seed(factory, message_count=600)
        first = await _call(factory, f"/api/v1/chat/conversations/{CONVERSATION}")
        assert first.status_code == 200, first.text
        data = first.json()["data"]
        assert len(data["messages"]) == 200, "默认页必须有界（最近 200 条）"
        page_queries = [
            sql
            for sql in statements
            if "from chat_messages" in sql.lower() and "order by" in sql.lower()
        ]
        assert page_queries and all("limit" in sql.lower() for sql in page_queries), (
            "历史消息必须由 SQL LIMIT 收敛，不得全量加载后再切片"
        )
        assert [msg["id"] for msg in data["messages"]] == [
            f"msg-{index:04d}" for index in range(401, 601)
        ], "消息必须按 seq 升序展示最近一页"
        assert data["has_more"] is True
        assert data["next_before_seq"] == 401

        second = await _call(
            factory,
            f"/api/v1/chat/conversations/{CONVERSATION}",
            before_seq=data["next_before_seq"],
        )
        second_data = second.json()["data"]
        assert [msg["id"] for msg in second_data["messages"]] == [
            f"msg-{index:04d}" for index in range(201, 401)
        ]
        assert second_data["has_more"] is True
        assert second_data["next_before_seq"] == 201

        last = await _call(
            factory,
            f"/api/v1/chat/conversations/{CONVERSATION}",
            before_seq=second_data["next_before_seq"],
            limit=500,
        )
        last_data = last.json()["data"]
        assert len(last_data["messages"]) == 200
        assert last_data["messages"][0]["id"] == "msg-0001"
        assert last_data["has_more"] is False
        assert last_data["next_before_seq"] is None
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", _before)
        await engine.dispose()


async def test_attachment_acl_scanned_once_per_request(monkeypatch):
    from app.services import document_acl

    calls = {"count": 0}
    original = document_acl.get_blocked_document_ids

    async def _counting(db, organization_id, viewer_user_id):
        calls["count"] += 1
        return await original(db, organization_id, viewer_user_id)

    monkeypatch.setattr(document_acl, "get_blocked_document_ids", _counting)
    engine, factory = await _factory()
    try:
        await _seed(factory, message_count=100, attachment_every=1)
        resp = await _call(factory, f"/api/v1/chat/conversations/{CONVERSATION}")
        assert resp.status_code == 200, resp.text
        messages = resp.json()["data"]["messages"]
        assert len(messages) == 100
        assert all(
            msg.get("files") == [{"id": "doc-1", "name": "one.pdf", "status": "done"}]
            for msg in messages
        )
        assert calls["count"] == 1, f"一次历史请求只能扫描一次附件 ACL，实际 {calls['count']} 次"
    finally:
        await engine.dispose()

"""公开知识库访问/聊天分析 API（批次四十六）判别用例。

变异点（每个用例标题即变异点）：
- 失败/限流/预算拒绝/功能关闭的公开请求也计数 → 计数用例红；
- 聊天生成失败也计数 → 失败用例红；
- 流式请求重复计数 → 流式用例红；
- 统计异常外溢到公开响应 → 隔离用例红；
- 删除功能门控 / 跨组织查询 / 权限门 → 管理 API 用例红；
- days 不 clamp → 窗口用例红；
- 响应含内部字段 → 形状/敏感字段断言红。
"""

from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import AsyncAdaptedQueuePool

import app.models  # noqa: F401
from app.api.v1.endpoints import public_kb as pb_endpoints
from app.core.config import settings
from app.core.database import Base, get_db
from app.core.security import get_current_user
from app.models.document import (
    Document,
    DocumentChunk,
    DocumentStatus,
    DocumentType,
    DocumentVisibility,
)
from app.models.knowledge_base import KnowledgeBase
from app.models.organization import Organization, user_organization
from app.models.public_kb import (
    DocumentPublication,
    KbPublication,
    KbPublicationDailyStats,
)
from app.models.rbac import (
    ORG_ADMIN_ROLE_NAME,
    Permission,
    PermissionType,
    Role,
    user_organization_role_association,
)
from app.models.user import User
from app.rag.citation_integrity import chunk_text_sha256, document_process_fingerprint
from app.rag.source_provenance import PARSER_ORIGINAL
from app.services import openai_compat_service as compat_service
from app.services import public_kb_analytics_service, public_kb_service
from app.services.share_link_service import share_token_digest

ORG = 1
OTHER_ORG = 2
ADMIN = 10
VIEWER = 11
OUTSIDER = 20
ROOT = 99
KB = "kb-main"
PUB = "pub-1"
TOKEN = "tok-public-1"

ANSWER_CHUNKS = ["根据", "制度 A，", "这是回答。"]
DOC_TEXT = "制度 A 正文"
DOC_CONTENT_SHA = "b" * 64


def _doc(doc_id: str, *, org_id: int = ORG, kb_id: str | None = KB) -> Document:
    return Document(
        id=doc_id,
        filename=f"{doc_id}.txt",
        file_path=f"{org_id}/secret/{doc_id}.txt",
        file_size=1,
        file_type=DocumentType.TXT,
        status=DocumentStatus.INDEXED,
        organization_id=org_id,
        uploaded_by=ADMIN,
        knowledge_base_id=kb_id,
        title=doc_id,
        version_seq=1,
        content_sha256=DOC_CONTENT_SHA,
        is_enabled=True,
        visibility=DocumentVisibility.ORGANIZATION,
    )


def _user(org: int, *, user_id: int = ADMIN, superuser: bool = False) -> SimpleNamespace:
    return SimpleNamespace(
        id=user_id,
        username=f"user{user_id}",
        is_active=True,
        is_superuser=superuser,
        organization_id=org,
        role="user",
    )


@pytest.fixture
async def factory(tmp_path):
    """真实 SQLite 文件：统计写入走独立 session，需要与请求 session 同库。"""
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'public-kb-analytics-api.db'}",
        connect_args={"timeout": 30},
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.execute(text("PRAGMA journal_mode=WAL"))
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as db:
        db.add_all(
            [
                User(
                    id=ADMIN,
                    username="admin1",
                    email="admin1@example.com",
                    hashed_password="h",
                    organization_id=ORG,
                ),
                User(
                    id=VIEWER,
                    username="viewer1",
                    email="viewer1@example.com",
                    hashed_password="h",
                    organization_id=ORG,
                ),
                User(
                    id=OUTSIDER,
                    username="admin2",
                    email="admin2@example.com",
                    hashed_password="h",
                    organization_id=OTHER_ORG,
                ),
                User(
                    id=ROOT,
                    username="root",
                    email="root@example.com",
                    hashed_password="h",
                    is_superuser=True,
                    organization_id=ORG,
                ),
            ]
        )
        await db.flush()
        db.add_all(
            [
                Organization(id=ORG, name="Org A", owner_id=ADMIN),
                Organization(id=OTHER_ORG, name="Org B", owner_id=OUTSIDER),
            ]
        )
        await db.flush()
        await db.execute(
            user_organization.insert(),
            [
                {"user_id": ADMIN, "organization_id": ORG},
                {"user_id": VIEWER, "organization_id": ORG},
                {"user_id": OUTSIDER, "organization_id": OTHER_ORG},
                {"user_id": ROOT, "organization_id": ORG},
            ],
        )
        view_perm = Permission(name=PermissionType.VIEW_ORGANIZATION.value, description="view org")
        db.add(view_perm)
        await db.flush()
        admin_role = Role(
            name=ORG_ADMIN_ROLE_NAME,
            description="组织管理员",
            is_system_role=False,
            permissions=[view_perm],
        )
        # 只读角色拥有 VIEW_ORGANIZATION 但不是组织管理员：用于验证管理员门。
        viewer_role = Role(
            name="Viewer",
            description="组织只读",
            is_system_role=False,
            permissions=[view_perm],
        )
        db.add_all([admin_role, viewer_role])
        await db.flush()
        await db.execute(
            user_organization_role_association.insert(),
            [
                {"user_id": ADMIN, "organization_id": ORG, "role_id": admin_role.id},
                {"user_id": VIEWER, "organization_id": ORG, "role_id": viewer_role.id},
            ],
        )
        db.add(KnowledgeBase(id=KB, organization_id=ORG, name="Main KB"))
        db.add(KnowledgeBase(id="kb-b", organization_id=OTHER_ORG, name="Org B KB"))
        db.add(_doc("doc-a"))
        # 批次 79：strict 引用核验会回读 document_chunks 的 parser 原文；
        # 合成命中也必须提供真实存储源，否则会被正确拒答（不得放宽核验）。
        db.add(
            DocumentChunk(
                id="chunk-doc-a",
                document_id="doc-a",
                document_version=1,
                chunk_sha256=chunk_text_sha256("制度 A 正文"),
                chunk_index=0,
                chunk_text="制度 A 正文",
                original_text="制度 A 正文",
                chunk_length=len("制度 A 正文"),
            )
        )
        db.add_all(
            [
                KbPublication(
                    id=PUB,
                    organization_id=ORG,
                    knowledge_base_id=KB,
                    token_hash=share_token_digest(TOKEN),
                    title="Public A",
                    enabled=True,
                    chat_enabled=True,
                    daily_token_budget=1_000_000,
                    created_by=ADMIN,
                ),
                KbPublication(
                    id="pub-2",
                    organization_id=OTHER_ORG,
                    knowledge_base_id="kb-b",
                    token_hash=share_token_digest("tok-public-2"),
                    title="Public B",
                    enabled=True,
                    chat_enabled=False,
                    created_by=OUTSIDER,
                ),
            ]
        )
        await db.flush()
        db.add(
            DocumentPublication(
                id="dp-1",
                organization_id=ORG,
                publication_id=PUB,
                document_id="doc-a",
                created_by=ADMIN,
            )
        )
        await db.commit()
    yield maker
    await engine.dispose()


class _FakePipeline:
    def __init__(self, hits):
        self.hits = hits
        self.calls: list[dict] = []

    async def search_knowledge_base(
        self, query, organization_id, top_k=5, document_ids=None, viewer_user_id=None, **kwargs
    ):
        self.calls.append(
            {
                "document_ids": document_ids,
                "viewer_user_id": viewer_user_id,
                "search_mode": kwargs.get("search_mode"),
            }
        )
        return self.hits, None


def _hit(doc_id: str) -> dict:
    return {
        "document_id": doc_id,
        "chunk_id": f"chunk-{doc_id}",
        "document_version": 1,
        "chunk_sha256": chunk_text_sha256(DOC_TEXT),
        "document_process_fingerprint": document_process_fingerprint(1, DOC_CONTENT_SHA),
        "prompt_text": DOC_TEXT,
        "original_text": DOC_TEXT,
        "text_provenance": PARSER_ORIGINAL,
        "snippet": "制度 A 片段",
        "score": 0.9,
    }


class _FakeRag:
    openai_client = object()

    def __init__(self, *, usage=(12, 7), stream_error=None):
        self.usage = usage
        self.stream_error = stream_error

    async def chat_stream(
        self,
        query,
        context,
        history=None,
        system_prompt_override=None,
        enable_compression=True,
        enable_masking=True,
        mask_mapping_sink=None,
        model_override=None,
        client_override=None,
        raise_user_errors=False,
    ):
        if self.stream_error is not None:
            raise self.stream_error
        for chunk in ANSWER_CHUNKS:
            yield chunk

    def get_last_token_usage(self):
        return self.usage


class _Ctx:
    def __init__(self, user, factory):
        self.user = user
        self.factory = factory

    async def __aenter__(self):
        from app.main import app

        user = self.user

        async def _user():
            return user

        async def _db():
            async with self.factory() as session:
                yield session

        app.dependency_overrides[get_current_user] = _user
        app.dependency_overrides[get_db] = _db
        self.app = app
        self.client = AsyncClient(transport=ASGITransport(app=app), base_url="http://kb")
        return self.client

    async def __aexit__(self, exc_type, exc, tb):
        await self.client.aclose()
        self.app.dependency_overrides.pop(get_current_user, None)
        self.app.dependency_overrides.pop(get_db, None)
        return False


@pytest.fixture
async def env(factory, monkeypatch):
    monkeypatch.setattr(settings, "PUBLIC_KB_ENABLED", True)
    monkeypatch.setattr(settings, "PUBLIC_KB_CHAT_ENABLED", True)
    monkeypatch.setattr(settings, "PUBLIC_KB_RATE_LIMIT_PER_MINUTE", 60)
    monkeypatch.setattr(settings, "PUBLIC_KB_CHAT_RATE_LIMIT_PER_MINUTE", 100)
    monkeypatch.setattr(settings, "PUBLIC_KB_CHAT_DAILY_TOKENS_DEFAULT", 50_000)
    monkeypatch.setattr(settings, "PUBLIC_KB_CHAT_MAX_HISTORY", 6)
    monkeypatch.setattr(settings, "PUBLIC_KB_CHAT_MAX_QUERY_CHARS", 200)
    # 统计写入走独立 session：把全局 AsyncSessionLocal 指向测试库。
    import app.core.database as database

    monkeypatch.setattr(database, "AsyncSessionLocal", factory)
    pipeline = _FakePipeline(hits=[_hit("doc-a")])
    monkeypatch.setattr(public_kb_service, "get_rag_pipeline", lambda: pipeline)
    rag = _FakeRag()
    monkeypatch.setattr(compat_service, "rag_service", rag)

    async def _noop(**kwargs):
        return None

    monkeypatch.setattr(pb_endpoints.audit_service, "log_activity", _noop)
    monkeypatch.setattr(pb_endpoints, "record_token_usage", _noop)
    pb_endpoints._RATE_BUCKETS.clear()
    yield SimpleNamespace(pipeline=pipeline, rag=rag, factory=factory)
    pb_endpoints._RATE_BUCKETS.clear()


async def _stats_row(factory, publication_id: str = PUB):
    async with factory() as db:
        return (
            await db.execute(
                select(KbPublicationDailyStats).where(
                    KbPublicationDailyStats.publication_id == publication_id
                )
            )
        ).scalar_one_or_none()


async def _chat(client, token: str = TOKEN, **payload):
    body = {"message": "制度怎么说？"}
    body.update(payload)
    return await client.post(f"/api/v1/public/kb/{token}/chat", json=body)


def _sse_frames(text: str) -> list[tuple[str, dict]]:
    frames: list[tuple[str, dict]] = []
    for block in text.strip().split("\n\n"):
        event = ""
        data: dict = {}
        for line in block.splitlines():
            if line.startswith("event: "):
                event = line[len("event: ") :]
            elif line.startswith("data: "):
                payload = line[len("data: ") :]
                data = json.loads(payload) if payload else {}
        if event:
            frames.append((event, data))
    return frames


async def test_metadata_view_counts_only_successful_reads(env, factory):
    async with _Ctx(_user(ORG), factory) as ac:
        ok1 = await ac.get(f"/api/v1/public/kb/{TOKEN}")
        # iframe 嵌入页（?embed=1）与公开页共用同一元数据端点：同样计一次 view。
        ok2 = await ac.get(f"/api/v1/public/kb/{TOKEN}?embed=1")
        assert ok1.status_code == ok2.status_code == 200

        missing = await ac.get("/api/v1/public/kb/does-not-exist")
        assert missing.status_code == 404

        # 限流：清桶后第一次 200 计数，第二次 429 不计数。
        settings.PUBLIC_KB_RATE_LIMIT_PER_MINUTE = 1
        pb_endpoints._RATE_BUCKETS.clear()
        first = await ac.get(f"/api/v1/public/kb/{TOKEN}")
        limited = await ac.get(f"/api/v1/public/kb/{TOKEN}")
        assert first.status_code == 200 and limited.status_code == 429

        # 功能关闭：统一 404，不计数。
        settings.PUBLIC_KB_ENABLED = False
        off = await ac.get(f"/api/v1/public/kb/{TOKEN}")
        assert off.status_code == 404
        settings.PUBLIC_KB_ENABLED = True

    row = await _stats_row(factory)
    assert row is not None
    assert row.views == 3
    assert (row.chat_requests, row.chat_messages, row.tokens) == (0, 0, 0)


async def test_chat_counts_only_completed_requests(env, factory):
    async with _Ctx(_user(ORG), factory) as ac:
        first = await _chat(ac)
        second = await _chat(ac)
        assert first.status_code == second.status_code == 200
        row = await _stats_row(factory)
        assert (row.chat_requests, row.chat_messages, row.tokens) == (2, 4, 38)

        # 生成失败（502）：不计分析，即便 token 成本仍按既有口径记账。
        env.rag.stream_error = RuntimeError("upstream boom")
        failed = await _chat(ac)
        assert failed.status_code == 502
        env.rag.stream_error = None
        row = await _stats_row(factory)
        assert (row.chat_requests, row.chat_messages, row.tokens) == (2, 4, 38)

        # 日预算拒绝（429）：不计。
        async with factory() as db:
            pub = await db.get(KbPublication, PUB)
            pub.daily_token_budget = 0
            await db.commit()
        denied = await _chat(ac)
        assert denied.status_code == 429
        assert denied.json()["error_code"] == "PUBLIC_KB_CHAT_BUDGET_EXCEEDED"
        async with factory() as db:
            pub = await db.get(KbPublication, PUB)
            pub.daily_token_budget = 1_000_000
            await db.commit()

        # 限流拒绝（429）：第一次 200 计数，第二次不计。
        settings.PUBLIC_KB_CHAT_RATE_LIMIT_PER_MINUTE = 1
        pb_endpoints._RATE_BUCKETS.clear()
        allowed = await _chat(ac)
        limited = await _chat(ac)
        assert allowed.status_code == 200 and limited.status_code == 429

        # 发布级聊天关闭（404）：不计。
        async with factory() as db:
            pub = await db.get(KbPublication, PUB)
            pub.chat_enabled = False
            await db.commit()
        settings.PUBLIC_KB_CHAT_RATE_LIMIT_PER_MINUTE = 100
        pb_endpoints._RATE_BUCKETS.clear()
        disabled = await _chat(ac)
        assert disabled.status_code == 404
        async with factory() as db:
            pub = await db.get(KbPublication, PUB)
            pub.chat_enabled = True
            await db.commit()

        # 全局开关关闭（404）：不计。
        settings.PUBLIC_KB_ENABLED = False
        off = await _chat(ac)
        assert off.status_code == 404
        settings.PUBLIC_KB_ENABLED = True

    row = await _stats_row(factory)
    assert (row.chat_requests, row.chat_messages, row.tokens) == (3, 6, 57)


async def test_stream_counts_once_and_error_or_empty_context_rules(env, factory):
    async with _Ctx(_user(ORG), factory) as ac:
        streamed = await _chat(ac, stream=True)
        assert streamed.status_code == 200
        frames = _sse_frames(streamed.text)
        assert [event for event, _ in frames][-1] == "done"
        row = await _stats_row(factory)
        assert (row.chat_requests, row.chat_messages, row.tokens) == (1, 2, 19)

        # 流式生成错误：返回 200 + SSE error，但不得计入分析。
        env.rag.stream_error = RuntimeError("stream boom")
        errored = await _chat(ac, stream=True)
        assert errored.status_code == 200
        assert [event for event, _ in _sse_frames(errored.text)][-1] == "error"
        env.rag.stream_error = None
        row = await _stats_row(factory)
        assert (row.chat_requests, row.chat_messages, row.tokens) == (1, 2, 19)

        # 零上下文成功（200 + done）：仍计 1 次请求 / 2 条消息，但 tokens=0，
        # 不能拿进程里最近一次 usage 充数。
        async with factory() as db:
            from sqlalchemy import delete

            await db.execute(delete(DocumentPublication))
            await db.commit()
        empty = await _chat(ac, stream=True)
        assert empty.status_code == 200
        assert [event for event, _ in _sse_frames(empty.text)] == ["sources", "done"]
        row = await _stats_row(factory)
        assert (row.chat_requests, row.chat_messages, row.tokens) == (2, 4, 19)


async def test_analytics_exception_never_breaks_public_response(env, factory, monkeypatch):
    async def _boom(*args, **kwargs):
        raise RuntimeError("analytics down")

    monkeypatch.setattr(pb_endpoints.analytics, "record_view", _boom)
    monkeypatch.setattr(pb_endpoints.analytics, "record_chat", _boom)

    async with _Ctx(_user(ORG), factory) as ac:
        meta = await ac.get(f"/api/v1/public/kb/{TOKEN}")
        chat = await _chat(ac)
        assert meta.status_code == 200
        assert chat.status_code == 200
        assert chat.json()["data"]["answer"] == "".join(ANSWER_CHUNKS)

    assert await _stats_row(factory) is None


async def test_admin_analytics_requires_org_admin_and_org_scope(env, factory):
    path = f"/api/v1/organizations/{ORG}/publications/{PUB}/analytics"

    # 组织管理员 + VIEW_ORGANIZATION：200，形状固定、不含内部字段。
    async with _Ctx(_user(ORG), factory) as ac:
        today = public_kb_analytics_service.utc_day()
        async with factory() as db:
            db.add(
                KbPublicationDailyStats(
                    publication_id=PUB,
                    day=today,
                    views=4,
                    chat_requests=1,
                    chat_messages=2,
                    tokens=19,
                )
            )
            await db.commit()
        resp = await ac.get(path)
        assert resp.status_code == 200, resp.text
        data = resp.json()["data"]
        assert data["days"] == 30
        assert len(data["series"]) == 30
        assert data["totals"] == {
            "views": 4,
            "chat_requests": 1,
            "chat_messages": 2,
            "tokens": 19,
        }
        assert set(data) == {"days", "totals", "series"}
        assert set(data["series"][-1]) == {
            "day",
            "views",
            "chat_requests",
            "chat_messages",
            "tokens",
        }
        for forbidden in ("token_hash", "organization_id", "publication_id", "created_by"):
            assert forbidden not in resp.text

    # 普通成员即使有 VIEW_ORGANIZATION 也只读、非管理员：403。
    async with _Ctx(_user(ORG, user_id=VIEWER), factory) as ac:
        assert (await ac.get(path)).status_code == 403

    # 跨组织非成员：404（不泄露组织/发布存在性）。
    async with _Ctx(_user(OTHER_ORG, user_id=OUTSIDER), factory) as ac:
        assert (await ac.get(path)).status_code == 404

    # 平台超管：可读任意组织；但发布仍按 org_id 过滤（跨组织发布 404）。
    async with _Ctx(_user(ORG, user_id=ROOT, superuser=True), factory) as ac:
        other = f"/api/v1/organizations/{OTHER_ORG}/publications/pub-2/analytics"
        assert (await ac.get(other)).status_code == 200
        cross = f"/api/v1/organizations/{OTHER_ORG}/publications/{PUB}/analytics"
        assert (await ac.get(cross)).status_code == 404


async def test_admin_analytics_gate_and_days_clamp(env, factory):
    path = f"/api/v1/organizations/{ORG}/publications/{PUB}/analytics"
    async with _Ctx(_user(ORG), factory) as ac:
        for query, expected in (
            ("", 30),
            ("?days=30", 30),
            ("?days=0", 1),
            ("?days=-5", 1),
            ("?days=1000", 90),
            ("?days=90", 90),
        ):
            resp = await ac.get(f"{path}{query}")
            assert resp.status_code == 200, resp.text
            data = resp.json()["data"]
            assert data["days"] == expected, query
            assert len(data["series"]) == expected

        # 功能门控关闭：404（即使调用者是组织管理员）。
        settings.PUBLIC_KB_ENABLED = False
        off = await ac.get(path)
        assert off.status_code == 404
        settings.PUBLIC_KB_ENABLED = True

        # 不存在发布：404。
        missing = await ac.get(
            f"/api/v1/organizations/{ORG}/publications/no-such-publication/analytics"
        )
        assert missing.status_code == 404


async def test_metadata_view_recording_does_not_starve_tiny_connection_pool(
    env, monkeypatch, tmp_path
):
    """F1 回归：元数据请求必须先释放请求 session，再做旁路统计。

    小池 size=1 / max_overflow=0 / timeout=1s，6 个并发元数据 GET：
    - 修复前每个请求先占住唯一连接，再开第二个 session → 必然 pool timeout；
      统计异常被服务层吞掉（views=0），部分请求还会在取连接时 500；
    - 修复后请求连接先关闭，统计复用同一连接 → 6 个请求 200、views=6，
      总耗时远低于 6×pool_timeout（不会出现 30s 级等待）。
    """
    import app.core.database as database

    pool_timeout = 5
    request_count = 6
    tiny_engine = create_async_engine(
        f"sqlite+aiosqlite:///{(tmp_path / 'tiny-pool.db').as_posix()}",
        poolclass=AsyncAdaptedQueuePool,
        pool_size=1,
        max_overflow=0,
        pool_timeout=pool_timeout,
        connect_args={"timeout": 30},
    )
    tiny_maker = async_sessionmaker(tiny_engine, expire_on_commit=False)
    try:
        async with tiny_engine.begin() as conn:
            await conn.exec_driver_sql("PRAGMA journal_mode=WAL")
            await conn.exec_driver_sql("PRAGMA synchronous=NORMAL")
            await conn.run_sync(Base.metadata.create_all)
        async with tiny_maker() as db:
            db.add(Organization(id=ORG, name="Tiny Pool Org", owner_id=ADMIN))
            await db.flush()
            db.add(
                KbPublication(
                    id=PUB,
                    organization_id=ORG,
                    knowledge_base_id=KB,
                    token_hash=share_token_digest(TOKEN),
                    title="Tiny public",
                    enabled=True,
                    chat_enabled=False,
                    created_by=ADMIN,
                )
            )
            await db.commit()

        # 统计服务与请求依赖必须共用同一个小池，才能复现 F1。
        monkeypatch.setattr(database, "AsyncSessionLocal", tiny_maker)
        started = time.perf_counter()
        async with _Ctx(_user(ORG), tiny_maker) as ac:
            responses = await asyncio.gather(
                *(ac.get(f"/api/v1/public/kb/{TOKEN}") for _ in range(request_count))
            )
        elapsed = time.perf_counter() - started
        async with tiny_maker() as db:
            row = (
                await db.execute(
                    select(KbPublicationDailyStats).where(
                        KbPublicationDailyStats.publication_id == PUB
                    )
                )
            ).scalar_one_or_none()
    finally:
        await tiny_engine.dispose()

    assert [response.status_code for response in responses] == [200] * request_count
    assert row is not None, "统计行缺失：统计 session 在请求连接释放前无法入池"
    assert row.views == request_count, "并发元数据请求出现 pool timeout，views 丢失"
    # 生产 pool_timeout=30s：若每请求串行等 30s，6 个请求约 180s。这里 60s 上界
    # 足以证明没有落到生产级 pool timeout；正常主机上本段为毫秒级。
    assert elapsed < 60.0, f"并发元数据请求疑似等待 pool timeout: {elapsed:.2f}s"

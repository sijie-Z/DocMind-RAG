"""批次四十九：缓存失效必须覆盖上传与重建失败路径。

- 上传：bump 代次即可让旧 key 不可达，同时**不得**再 SCAN 清理缓存；
- Worker 重建：旧 ES 删除开始后任何失败都必须先 bump 代次（旧结果不可达）。
"""

from __future__ import annotations

import io
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool
from starlette.datastructures import UploadFile

import app.models  # noqa: F401 — create_all 需要全部表
import app.worker.doc_processor as doc_processor_mod
from app.api.v1.endpoints import documents as documents_ep
from app.core.database import Base
from app.models.document import DocumentType
from app.models.organization import Organization
from app.models.user import User
from app.rag import cache as cache_module
from app.rag.cache import RetrievalCache, acl_generation


class _FakeRedis:
    """最小 Redis 替身：记录是否发生 SCAN，键值供代次/精确缓存使用。"""

    def __init__(self) -> None:
        self.values: dict[str, str] = {}
        self.scan_calls = 0

    async def get(self, key: str):
        return self.values.get(key)

    async def setex(self, key: str, _ttl: int, value: str) -> None:
        self.values[key] = value

    async def incr(self, key: str) -> int:
        value = int(self.values.get(key, "0")) + 1
        self.values[key] = str(value)
        return value

    async def scan_iter(self, match: str = "*", count: int = 100):
        self.scan_calls += 1
        if False:  # pragma: no cover - 保持 async generator 语义
            yield ""
        return

    async def delete(self, key: str) -> None:
        self.values.pop(key, None)


@pytest.fixture
def upload_db():
    return create_async_engine(
        "sqlite+aiosqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )


@pytest.mark.asyncio
async def test_upload_bumps_generation_without_scanning_cache(monkeypatch, upload_db):
    async with upload_db.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(upload_db, expire_on_commit=False)
    async with maker() as seed:
        seed.add(Organization(id=1, name="upload-org", owner_id=7))
        seed.add(
            User(
                id=7,
                username="uploader",
                email="uploader@example.invalid",
                hashed_password="x",
                organization_id=1,
            )
        )
        await seed.commit()

    fake = _FakeRedis()
    monkeypatch.setattr(cache_module, "_get_redis", lambda: fake)
    monkeypatch.setattr(cache_module, "_ACL_GENERATION_LOCAL", {})
    monkeypatch.setattr(documents_ep.minio_client, "stat_object", MagicMock(return_value={}))
    monkeypatch.setattr(documents_ep.kafka_producer, "send_message", AsyncMock(return_value=True))

    query = f"upload-invalidation-{uuid.uuid4().hex}"
    cache = RetrievalCache()
    before = await acl_generation(1)
    await cache.set(query, 1, 5, [{"chunk_id": "old"}], acl_generation=before)
    assert await cache.get(query, 1, 5, acl_generation=before) == [{"chunk_id": "old"}]

    async with maker() as db:
        user = await db.merge(
            User(
                id=7,
                username="uploader",
                email="uploader@example.invalid",
                hashed_password="x",
                organization_id=1,
            )
        )
        response = await documents_ep.upload_document(
            file=UploadFile(io.BytesIO(b"policy text\n"), filename="policy.txt"),
            title=None,
            description=None,
            tags=None,
            db=db,
            current_user=user,
            knowledge_base_id=None,
        )
    assert response["success"] is True

    after = await acl_generation(1)
    assert after == before + 1, "上传必须推进 ACL 代次（变异：去掉 bump -> 本断言 RED）"
    assert await cache.get(query, 1, 5, acl_generation=after) is None, "上传后旧缓存结果必须不可达"
    assert await cache.get(query, 1, 5, acl_generation=before) == [{"chunk_id": "old"}], (
        "旧键物理残留、靠代次退出即可（不应被删除）"
    )
    assert fake.scan_calls == 0, "上传只 bump 代次，不得 SCAN 清理缓存"
    await upload_db.dispose()


class _FakeSession:
    def __init__(self) -> None:
        self.added: list = []
        self.commits = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def execute(self, _stmt):
        res = MagicMock()
        res.first.return_value = None
        return res

    def add_all(self, rows) -> None:
        self.added.extend(rows)

    async def commit(self) -> None:
        self.commits += 1


class _FakeES:
    async def delete_by_query(self, **_kwargs):
        return {"deleted": 2, "failures": [], "timed_out": False}

    async def count(self, **_kwargs):
        return {"count": 0}


@pytest.mark.asyncio
async def test_failed_reindex_bumps_generation_before_bulk_failure(monkeypatch):
    """旧 ES 删除后 bulk 失败：代次必须已经 bump，旧结果不可继续命中。"""
    bump = AsyncMock(return_value=1)
    monkeypatch.setattr(cache_module, "bump_acl_generation", bump)
    session = _FakeSession()
    monkeypatch.setattr(doc_processor_mod, "AsyncSessionLocal", lambda: session)
    monkeypatch.setattr(
        doc_processor_mod, "create_index_if_not_exists", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(doc_processor_mod, "get_elasticsearch", AsyncMock(return_value=_FakeES()))
    monkeypatch.setattr(
        doc_processor_mod.ElasticsearchTools,
        "bulk_index_documents",
        AsyncMock(side_effect=RuntimeError("bulk down")),
    )

    document = SimpleNamespace(
        id="doc-b49-reindex-fail",
        organization_id=42,
        filename="reindex-fail.txt",
        file_type=DocumentType.TXT,
        file_size=10,
        created_at=datetime.now(UTC),
        uploaded_by=7,
        is_enabled=True,
    )
    chunks = [
        {"chunk_text": "a" * 20, "chunk_length": 20, "chunk_index": 0, "metadata": {}},
        {"chunk_text": "b" * 20, "chunk_length": 20, "chunk_index": 1, "metadata": {}},
    ]
    embeddings = [[0.1, 0.2], [0.3, 0.4]]

    with pytest.raises(RuntimeError, match="bulk down"):
        await doc_processor_mod.DocumentProcessor()._replace_document_state(
            document, chunks, embeddings
        )

    assert session.commits >= 1
    assert bump.await_count >= 1, "旧 ES 删除开始后必须先 bump 代次"
    assert bump.await_args_list[0].args == (42,)

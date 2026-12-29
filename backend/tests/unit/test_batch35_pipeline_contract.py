"""批次三十五：CI 契约、哨兵门控元测试、嵌入替身契约与 pipeline 清理 spy。

全部用例不依赖真实服务（哨兵元测试在子进程指向不可达端口），因此在本机
（Docker 不可用）也能作为 E2E 契约的本地安全网：

1. ``ci-fast.yml`` / ``ci-nightly.yml`` 的 pipeline 契约：integration job 必须
   同时提供 MySQL/Redis/ES/MinIO/Kafka，并设置 ``RUN_INTEGRATION=1`` /
   ``REQUIRE_MINIO_KAFKA=1``；ci-fast 测试步骤只跑 ``tests/integration/``（含新
   E2E）及同进程 issue #160 日志隔离守护测试，不再重复执行整套 ``tests/``。
2. **哨兵元测试**：``REQUIRE_MINIO_KAFKA=1``、**不设** ``RUN_INTEGRATION``、
   五类服务均不可达时，pipeline 哨兵节点必须返回非零并输出原因。
3. 确定性 embedding 替身的维度/稳定性/非零契约。
4. pipeline 清理**唯一实现**逐一调用五类删除器（ES/DB/MinIO/Kafka/Redis）；
   清理 wrapper 在成功与失败路径都会执行；E2E 用例必须经由 wrapper 清理
   （静态调用点守卫）。删除任何一处清理调用都会让本文件变红。
5. 真实 processor 接线（本地可观测）：``_replace_document_state`` 必须把本文档的
   chunk + embedding 交给 ES bulk；``_get_embeddings`` 必须调用
   ``embedding_service.get_embeddings``（清洗后的文本）。绕过任一处都会让本文件变红。
6. B1/M1 本地证明：``get_rag_pipeline`` 清缓存后丢弃携带真实 LLM 客户端的旧管线；
   Redis 记录代理能证明文档锁由真实客户端 SETNX 获取；清理读回 helper 有界。
   静态守卫用 AST 统计真实调用（注释/字符串中的同名文本不能冒充调用），并有
   comment-only 负例测试。
"""

from __future__ import annotations

import ast
import inspect
import os
import subprocess
import sys
import textwrap
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from aiokafka.protocol.admin import DeleteGroupsRequest_v0
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401  # 注册全部表供 create_all（SQLite 本地路径）
import app.worker.doc_processor as doc_processor_mod
import tests.integration.test_kafka_worker_pipeline_e2e as e2e_mod
from app.core.config import settings
from app.core.database import Base
from app.models.document import Document, DocumentChunk, DocumentStatus, DocumentType
from app.models.knowledge_base import KnowledgeBase
from app.models.knowledge_job import KnowledgeJobStatus, KnowledgeProcessingJob
from app.models.organization import Organization
from app.models.user import User
from app.worker.doc_processor import DocumentProcessor
from tests.integration.test_kafka_worker_pipeline_e2e import (
    _assert_pipeline_results,
    _cleanup_pipeline_resources,
    _clear_pipeline_redis_keys,
    _committed_offset_value,
    _consumer_group_absence_problem,
    _consumer_group_absent_best_effort,
    _delete_es_document_chunks,
    _delete_kafka_topic_and_group,
    _delete_pipeline_db_rows,
    _deterministic_vector,
    _lock_acquired_via_real_redis,
    _PipelineResources,
    _RecordingRedisClient,
    _remove_minio_bucket_object,
    _reset_pipeline_process_singletons,
    _run_e2e_with_pipeline_cleanup,
    _wait_commit,
    _wait_redis_key_absent,
)

REPO_ROOT = Path(__file__).resolve().parents[3]

_PIPELINE_SERVICES = ("mysql", "redis", "elasticsearch", "minio", "kafka")


def _workflow(relative: str) -> dict:
    return yaml.safe_load((REPO_ROOT / relative).read_text(encoding="utf-8"))


# ── CI 契约：服务与门控都在，测试步骤会收集 E2E ─────────────────────


def test_ci_fast_pipeline_services_contract():
    workflow = _workflow(".github/workflows/ci-fast.yml")
    job = workflow["jobs"]["integration"]
    services = job["services"]
    for name in _PIPELINE_SERVICES:
        assert name in services, f"ci-fast integration job 缺少 {name} service"

    env = job["env"]
    assert env["RUN_INTEGRATION"] == "1"
    assert env["REQUIRE_MINIO_KAFKA"] == "1"
    # worker 链路额外依赖 ES/Redis/MySQL（哨兵按同一 env 探测）。
    assert env["ELASTICSEARCH_HOSTS"] == '["http://localhost:9200"]'
    assert env["REDIS_HOST"] == "127.0.0.1"
    assert env["DATABASE_URL"].startswith("mysql+aiomysql://")

    runs = "\n".join(step.get("run", "") for step in job["steps"])
    assert "python -m pytest tests/integration/" in runs, (
        "integration job 必须跑 tests/integration/，否则新 E2E 不会被 CI 收集"
    )
    assert "tests/unit/test_init_db_create_all_gating.py" in runs
    assert "tests/unit/test_schema_guard.py" in runs
    assert "python -m pytest tests/ " not in runs, "不得在 integration job 中重跑整套快速测试"


def test_ci_nightly_pipeline_services_contract():
    workflow = _workflow(".github/workflows/ci-nightly.yml")
    job = workflow["jobs"]["backend-integration"]
    services = job["services"]
    for name in _PIPELINE_SERVICES:
        assert name in services, f"nightly integration job 缺少 {name} service"

    # nightly 的 RUN_INTEGRATION 在工作流级 env；REQUIRE 在 job env。
    assert workflow["env"]["RUN_INTEGRATION"] == "1"
    assert job["env"]["REQUIRE_MINIO_KAFKA"] == "1"
    runs = "\n".join(step.get("run", "") for step in job["steps"])
    assert "python -m pytest tests/integration/" in runs


# ── 哨兵元测试：REQUIRE=1 + 无服务 + 无 RUN_INTEGRATION 必须失败 ─────


def test_pipeline_sentinel_fails_with_require_and_without_run_integration(tmp_path):
    backend = Path(__file__).resolve().parents[2]
    env = os.environ.copy()
    env.pop("RUN_INTEGRATION", None)
    env.update(
        {
            "REQUIRE_MINIO_KAFKA": "1",
            "MINIO_ACCESS_KEY": "sentinel-meta-access",
            "MINIO_SECRET_KEY": "sentinel-meta-secret",
            "MINIO_ENDPOINT": "127.0.0.1:1",
            "MINIO_SECURE": "false",
            "KAFKA_BOOTSTRAP_SERVERS": "127.0.0.1:1",
            "ELASTICSEARCH_HOSTS": '["http://127.0.0.1:1"]',
            "REDIS_HOST": "127.0.0.1",
            "REDIS_PORT": "1",
            "DATABASE_URL": "mysql+aiomysql://root:root@127.0.0.1:1/test_db",
            "PYTHONIOENCODING": "utf-8",
        }
    )
    command = [
        sys.executable,
        "-m",
        "pytest",
        "tests/integration/test_kafka_worker_pipeline_e2e.py"
        "::test_pipeline_ci_services_not_silently_skipped",
        "-q",
        "-p",
        "no:cacheprovider",
        f"--basetemp={tmp_path / 'basetemp'}",
    ]

    def _run_sentinel() -> subprocess.CompletedProcess:
        return subprocess.run(
            command,
            cwd=backend,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=180,
        )

    completed: subprocess.CompletedProcess | None = None
    last_error: OSError | None = None
    for _attempt in range(3):
        try:
            completed = _run_sentinel()
            break
        except OSError as exc:
            # Windows 高负载下偶发子进程句柄错误（如 WinError 6）：短暂退避后重试；
            # 真正的哨兵语义断言仍在下面按输出/退出码执行。
            last_error = exc
            time.sleep(1.0)
    if completed is None:
        pytest.fail(f"哨兵子进程启动失败（3 次重试均 OSError）：{last_error}")
    output = completed.stdout + completed.stderr
    assert completed.returncode != 0, (
        "pipeline 哨兵在 REQUIRE=1 且无服务/无 RUN_INTEGRATION 时应失败，"
        "但 pytest 返回 0：\n" + output[-2000:]
    )
    assert "pipeline E2E 所需真实服务不可用" in output, output[-3000:]
    # 哨兵必须把五类服务的问题都报出来（不只是 MinIO/Kafka）。
    for marker in ("MySQL", "Redis", "Elasticsearch", "MinIO", "Kafka"):
        assert marker in output, f"哨兵输出缺少 {marker} 不可达原因：\n{output[-3000:]}"


# ── 确定性 embedding 替身契约 ────────────────────────────────────────


def test_deterministic_vector_dimension_stability_and_non_zero():
    first = _deterministic_vector("同一段文本", 16)
    second = _deterministic_vector("同一段文本", 16)
    other = _deterministic_vector("另一段文本", 16)

    assert len(first) == len(second) == len(other) == 16
    assert first == second, "同文本必须产生确定性向量（重跑稳定）"
    assert first != other, "不同文本必须产生不同向量"
    assert any(abs(value) > 1e-12 for value in first), "向量不得为零"


# ── 清理唯一实现：五类删除器逐一被调用 ───────────────────────────────


class _Recorder:
    def __init__(self, name: str) -> None:
        self.name = name
        self.calls: list[tuple] = []

    async def __call__(self, *args, **kwargs) -> None:
        self.calls.append((args, kwargs))


@pytest.mark.asyncio
async def test_cleanup_pipeline_resources_invokes_every_deleter(monkeypatch):
    recorders = {
        name: _Recorder(name)
        for name in (
            "_delete_kafka_topic_and_group",
            "_delete_es_document_chunks",
            "_remove_minio_bucket_object",
            "_clear_pipeline_redis_keys",
            "_delete_pipeline_db_rows",
        )
    }
    for name, recorder in recorders.items():
        monkeypatch.setattr(e2e_mod, name, recorder)

    resources = _PipelineResources(
        maker=object(),
        es_client=object(),
        raw_minio=object(),
        bucket="bucket",
        object_name="object",
        topic="topic",
        group_id="group",
        org_id=7,
        kb_id="kb",
        user_id=9,
        document_id="doc",
    )

    await _cleanup_pipeline_resources(resources)

    for name, recorder in recorders.items():
        assert recorder.calls, f"清理实现必须调用 {name}"

    kafka_args, _ = recorders["_delete_kafka_topic_and_group"].calls[0]
    assert kafka_args == (None, "topic", "group")
    es_args, _ = recorders["_delete_es_document_chunks"].calls[0]
    assert es_args == (resources.es_client, "doc", 7)
    minio_args, _ = recorders["_remove_minio_bucket_object"].calls[0]
    assert minio_args == (resources.raw_minio, "bucket", "object")
    redis_args, _ = recorders["_clear_pipeline_redis_keys"].calls[0]
    assert redis_args == (None, "doc", 7)
    db_kwargs = recorders["_delete_pipeline_db_rows"].calls[0][1]
    assert db_kwargs == {
        "document_id": "doc",
        "org_id": 7,
        "kb_id": "kb",
        "user_id": 9,
    }


@pytest.mark.asyncio
async def test_cleanup_wrapper_runs_on_success_and_failure(monkeypatch):
    cleanup_calls: list[_PipelineResources] = []

    async def fake_cleanup(resources) -> None:
        cleanup_calls.append(resources)

    monkeypatch.setattr(e2e_mod, "_cleanup_pipeline_resources", fake_cleanup)
    resources = _PipelineResources()

    ran: list[bool] = []

    async def body_ok() -> None:
        ran.append(True)

    await _run_e2e_with_pipeline_cleanup(resources, body_ok)
    assert ran == [True]
    assert cleanup_calls == [resources]

    async def body_fail() -> None:
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        await _run_e2e_with_pipeline_cleanup(resources, body_fail)
    assert cleanup_calls == [resources, resources], "失败路径也必须清理"


def test_e2e_test_invokes_pipeline_cleanup_wrapper():
    """静态调用点守卫：E2E 用例删除 wrapper 调用会让本用例变红。"""
    source = inspect.getsource(e2e_mod.test_kafka_worker_document_pipeline_e2e)
    assert "_run_e2e_with_pipeline_cleanup(resources, _body)" in source


# ── 清理实现的行为 spy（只在本地/SQLite，无真实服务）─────────────────


@pytest.mark.asyncio
async def test_delete_pipeline_db_rows_removes_all_test_rows():
    engine = create_async_engine(
        "sqlite+aiosqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        maker = async_sessionmaker(engine, expire_on_commit=False)
        suffix = uuid.uuid4().hex[:8]
        async with maker() as db:
            user = User(
                username=f"b35c-{suffix}",
                email=f"b35c-{suffix}@example.com",
                hashed_password="x",
                role="user",
                is_active=True,
            )
            db.add(user)
            await db.flush()
            org = Organization(name=f"b35c-org-{suffix}", owner_id=user.id)
            db.add(org)
            await db.flush()
            kb = KnowledgeBase(
                id=str(uuid.uuid4()),
                organization_id=org.id,
                name=f"b35c-kb-{suffix}",
                created_by=user.id,
            )
            db.add(kb)
            await db.flush()
            document = Document(
                id=str(uuid.uuid4()),
                filename=f"b35c-{suffix}.txt",
                file_path=f"documents/{org.id}/{uuid.uuid4().hex}.txt",
                file_size=10,
                file_type=DocumentType.TXT,
                mime_type="text/plain",
                organization_id=org.id,
                knowledge_base_id=kb.id,
                uploaded_by=user.id,
                status=DocumentStatus.PENDING,
                chunk_count=0,
            )
            db.add(document)
            await db.flush()
            db.add(
                DocumentChunk(
                    id=str(uuid.uuid4()),
                    document_id=document.id,
                    chunk_index=0,
                    chunk_text="hello",
                    chunk_length=5,
                )
            )
            db.add(
                KnowledgeProcessingJob(
                    document_id=document.id,
                    organization_id=org.id,
                    trigger_type="upload",
                    status=KnowledgeJobStatus.QUEUED,
                    retry_count=0,
                    local_fallback=False,
                )
            )
            await db.commit()
            org_id, kb_id, user_id, document_id = (
                org.id,
                kb.id,
                user.id,
                document.id,
            )

        await _delete_pipeline_db_rows(
            maker,
            document_id=document_id,
            org_id=org_id,
            kb_id=kb_id,
            user_id=user_id,
        )

        async with maker() as db:
            counts = {
                "chunks": (
                    await db.execute(
                        select(func.count()).where(DocumentChunk.document_id == document_id)
                    )
                ).scalar(),
                "jobs": (
                    await db.execute(
                        select(func.count()).where(KnowledgeProcessingJob.organization_id == org_id)
                    )
                ).scalar(),
                "documents": (
                    await db.execute(select(func.count()).where(Document.organization_id == org_id))
                ).scalar(),
                "kbs": (
                    await db.execute(select(func.count()).where(KnowledgeBase.id == kb_id))
                ).scalar(),
                "orgs": (
                    await db.execute(select(func.count()).where(Organization.id == org_id))
                ).scalar(),
                "users": (
                    await db.execute(select(func.count()).where(User.id == user_id))
                ).scalar(),
            }
        assert counts == {key: 0 for key in counts}, counts
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_delete_es_document_chunks_filters_document_and_org():
    calls: list[dict] = []

    class _FakeES:
        async def delete_by_query(self, **kwargs):
            calls.append(kwargs)
            return {"deleted": 1, "failures": [], "timed_out": False}

    await _delete_es_document_chunks(_FakeES(), "doc-1", 42)

    assert len(calls) == 1
    call = calls[0]
    assert call["index"] == settings.ELASTICSEARCH_INDEX_NAME
    assert call["refresh"] is True
    filters = call["query"]["bool"]["filter"]
    assert {"term": {"document_id": "doc-1"}} in filters
    assert {"term": {"organization_id": "42"}} in filters


@pytest.mark.asyncio
async def test_remove_minio_bucket_object_removes_object_and_bucket():
    class _FakeRaw:
        def __init__(self) -> None:
            self.removed: list[tuple[str, str]] = []
            self.buckets: list[str] = []

        def list_objects(self, bucket: str, recursive: bool = True):
            return [SimpleNamespace(object_name="documents/7/x.txt")]

        def remove_object(self, bucket: str, object_name: str) -> None:
            self.removed.append((bucket, object_name))

        def remove_bucket(self, bucket: str) -> None:
            self.buckets.append(bucket)

    raw = _FakeRaw()

    await _remove_minio_bucket_object(raw, "b35-bucket", "documents/7/x.txt")

    assert ("b35-bucket", "documents/7/x.txt") in raw.removed
    assert raw.buckets == ["b35-bucket"]


@pytest.mark.asyncio
async def test_delete_kafka_topic_and_group_requests_group_then_topic():
    class _FakeAdmin:
        def __init__(self) -> None:
            self.groups: list[list[str]] = []
            self.topics: list[list[str]] = []

        async def _send_to_controller(self, request):
            built = request.build(DeleteGroupsRequest_v0)
            self.groups.append(list(built.groups_names))
            return SimpleNamespace(results=[])

        async def delete_topics(self, topics, timeout_ms: int = 0):
            self.topics.append(list(topics))
            return

    admin = _FakeAdmin()

    await _delete_kafka_topic_and_group(admin, "b35-topic", "b35-group")

    assert admin.groups == [["b35-group"]], "必须用 DeleteGroups 协议删除本测试 group"
    assert admin.topics == [["b35-topic"]], "必须删除本测试 topic"


@pytest.mark.asyncio
async def test_clear_pipeline_redis_keys_deletes_doc_graph_and_worker_keys():
    class _FakeRedis:
        def __init__(self) -> None:
            self.deleted: list[list[str]] = []

        async def delete(self, *keys: str):
            self.deleted.append(list(keys))

    redis = _FakeRedis()

    await _clear_pipeline_redis_keys(redis, "doc-1", 42)

    keys = set(redis.deleted[0])
    assert "doc:doc-1:processing" in keys
    assert "rag:graph:42" in keys
    assert "rag:graph:docs:42" in keys
    assert any(key.startswith("worker:") and key.endswith(":alive") for key in keys)


# ── E2E 断言助手：SQLite + fake ES 本地驱动（不依赖真实服务）─────────


class _FakeIndices:
    async def refresh(self, **kwargs):
        return None


class _FakePipelineES:
    """按 query 形状返回固定 chunk；全文腿（must）返回首条。"""

    def __init__(self, sources: list[dict]) -> None:
        self._sources = list(sources)
        self.indices = _FakeIndices()

    async def search(self, **kwargs):
        query = kwargs.get("query", {})
        if "must" in query.get("bool", {}):
            hits = [{"_source": self._sources[0]}] if self._sources else []
        else:
            hits = [{"_source": source} for source in self._sources]
        return {"hits": {"hits": hits}}


async def _seed_indexed_state(maker, *, suffix: str, contents: list[str]) -> SimpleNamespace:
    now = datetime.now(UTC)
    async with maker() as db:
        user = User(
            username=f"b35a-{suffix}",
            email=f"b35a-{suffix}@example.com",
            hashed_password="x",
            role="user",
            is_active=True,
        )
        db.add(user)
        await db.flush()
        org = Organization(name=f"b35a-org-{suffix}", owner_id=user.id)
        db.add(org)
        await db.flush()
        kb = KnowledgeBase(
            id=str(uuid.uuid4()),
            organization_id=org.id,
            name=f"b35a-kb-{suffix}",
            created_by=user.id,
        )
        db.add(kb)
        await db.flush()
        filename = f"b35a-{suffix}.txt"
        document = Document(
            id=str(uuid.uuid4()),
            filename=filename,
            file_path=f"documents/{org.id}/{uuid.uuid4().hex}.txt",
            file_size=10,
            file_type=DocumentType.TXT,
            mime_type="text/plain",
            organization_id=org.id,
            knowledge_base_id=kb.id,
            uploaded_by=user.id,
            status=DocumentStatus.INDEXED,
            chunk_count=len(contents),
            content_length=sum(len(content) for content in contents),
            parsed_at=now,
            indexed_at=now,
        )
        db.add(document)
        await db.flush()
        job = KnowledgeProcessingJob(
            document_id=document.id,
            organization_id=org.id,
            trigger_type="upload",
            status=KnowledgeJobStatus.SUCCESS,
            retry_count=0,
            local_fallback=False,
            finished_at=now,
        )
        db.add(job)
        await db.flush()
        await db.commit()
        return SimpleNamespace(
            org_id=org.id,
            document_id=document.id,
            job_id=job.id,
            filename=filename,
        )


def _fake_pipeline_sources(
    seeded: SimpleNamespace, contents: list[str], *, dimension: int = 4
) -> list[dict]:
    return [
        {
            "document_id": seeded.document_id,
            "organization_id": str(seeded.org_id),
            "filename": seeded.filename,
            "chunk_id": f"chunk-{index}",
            "chunk_index": index,
            "content": content,
            "chunk_text": content,
            "embedding": [0.1] * dimension,
        }
        for index, content in enumerate(contents)
    ]


@pytest.mark.asyncio
async def test_assert_pipeline_results_accepts_consistent_indexed_state():
    engine = create_async_engine(
        "sqlite+aiosqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        maker = async_sessionmaker(engine, expire_on_commit=False)
        suffix = uuid.uuid4().hex[:8]
        marker = f"b35assert{suffix}"
        contents = [f"{marker} first chunk", "second chunk text"]
        seeded = await _seed_indexed_state(maker, suffix=suffix, contents=contents)
        resources = _PipelineResources(
            maker=maker,
            es_client=_FakePipelineES(_fake_pipeline_sources(seeded, contents)),
            org_id=seeded.org_id,
            document_id=seeded.document_id,
            job_id=seeded.job_id,
        )

        await _assert_pipeline_results(
            resources,
            marker=marker,
            dimension=4,
            embedding_calls=[list(contents)],
            embedding_dims=[[4 for _ in contents]],
            beats=[1.0, 2.0, 3.0],
        )
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_assert_pipeline_results_rejects_wrong_embedding_dimension():
    engine = create_async_engine(
        "sqlite+aiosqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        maker = async_sessionmaker(engine, expire_on_commit=False)
        suffix = uuid.uuid4().hex[:8]
        marker = f"b35assert{suffix}"
        contents = [f"{marker} first chunk"]
        seeded = await _seed_indexed_state(maker, suffix=suffix, contents=contents)
        resources = _PipelineResources(
            maker=maker,
            es_client=_FakePipelineES(_fake_pipeline_sources(seeded, contents, dimension=3)),
            org_id=seeded.org_id,
            document_id=seeded.document_id,
            job_id=seeded.job_id,
        )

        with pytest.raises(AssertionError, match="维度"):
            await _assert_pipeline_results(
                resources,
                marker=marker,
                dimension=4,
                embedding_calls=[list(contents)],
                embedding_dims=[[3 for _ in contents]],
                beats=[1.0, 2.0, 3.0],
            )
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_assert_pipeline_results_requires_embedding_standin_call():
    """嵌入替身未被调用时断言必须变红（本地可观测的替身调用契约）。"""
    engine = create_async_engine(
        "sqlite+aiosqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        maker = async_sessionmaker(engine, expire_on_commit=False)
        suffix = uuid.uuid4().hex[:8]
        marker = f"b35assert{suffix}"
        contents = [f"{marker} first chunk"]
        seeded = await _seed_indexed_state(maker, suffix=suffix, contents=contents)
        resources = _PipelineResources(
            maker=maker,
            es_client=_FakePipelineES(_fake_pipeline_sources(seeded, contents)),
            org_id=seeded.org_id,
            document_id=seeded.document_id,
            job_id=seeded.job_id,
        )

        with pytest.raises(AssertionError, match="嵌入替身"):
            await _assert_pipeline_results(
                resources,
                marker=marker,
                dimension=4,
                embedding_calls=[],
                embedding_dims=[],
                beats=[1.0, 2.0, 3.0],
            )
    finally:
        await engine.dispose()


# ── 真实 processor 接线守卫（本地可观测，无真实 ES/embedding）─────────


class _FakeReplaceSession:
    """`_replace_document_state` 的 DB 会话替身（只记录 add_all/commit）。"""

    def __init__(self) -> None:
        self.added: list = []
        self.commits = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def execute(self, *args, **kwargs):
        return None

    def add_all(self, rows) -> None:
        self.added.extend(rows)

    async def commit(self) -> None:
        self.commits += 1


@pytest.mark.asyncio
async def test_replace_document_state_bulk_indexes_chunks_with_embeddings(monkeypatch):
    """m03 守卫：真实 `_replace_document_state` 必须把 chunk + embedding 交给 ES bulk。

    删除 bulk 调用（processor 不再写 ES）会让本用例 RED —— 全程无真实 ES。
    """
    bulk_calls: list[list[dict]] = []

    async def fake_bulk(actions):
        bulk_calls.append(list(actions))

    async def fake_get_es():
        class _FakeES:
            async def delete_by_query(self, **kwargs):
                return {"deleted": 0, "failures": [], "timed_out": False}

            async def count(self, **kwargs):
                return {"count": 0}

        return _FakeES()

    async def async_noop(*args, **kwargs):
        return None

    async def fake_clear_for_org(self, org_id):
        return None

    from app.rag import cache as cache_mod

    session = _FakeReplaceSession()
    monkeypatch.setattr(doc_processor_mod, "AsyncSessionLocal", lambda: session)
    monkeypatch.setattr(doc_processor_mod, "create_index_if_not_exists", async_noop)
    monkeypatch.setattr(doc_processor_mod, "get_elasticsearch", fake_get_es)
    monkeypatch.setattr(
        doc_processor_mod.ElasticsearchTools,
        "bulk_index_documents",
        staticmethod(fake_bulk),
    )
    monkeypatch.setattr(doc_processor_mod, "_verify_indexed", async_noop)
    monkeypatch.setattr(cache_mod.RetrievalCache, "clear_for_org", fake_clear_for_org)
    monkeypatch.setattr(cache_mod.SemanticCache, "clear_for_org", fake_clear_for_org)

    document = SimpleNamespace(
        id="doc-b35-m03",
        organization_id=42,
        filename="b35-m03.txt",
        file_type=DocumentType.TXT,
        file_size=10,
        created_at=datetime.now(UTC),
        uploaded_by=7,
        is_enabled=True,
    )
    chunks = [
        {
            "chunk_text": "first chunk text",
            "chunk_length": 16,
            "chunk_index": 0,
            "metadata": {},
        },
        {
            "chunk_text": "second chunk text",
            "chunk_length": 17,
            "chunk_index": 1,
            "metadata": {},
        },
    ]
    embeddings = [[0.11, 0.12], [0.21, 0.22]]

    await DocumentProcessor()._replace_document_state(document, chunks, embeddings)

    assert len(bulk_calls) == 1, "ES bulk 必须被调用一次（移除 ES 写入会让本断言 RED）"
    actions = bulk_calls[0]
    assert len(actions) == len(chunks)
    for action, chunk, embedding in zip(actions, chunks, embeddings, strict=True):
        source = action["_source"]
        assert action["_index"] == settings.ELASTICSEARCH_INDEX_NAME
        assert action["_id"] == f"{document.id}_{source['chunk_id']}"
        assert source["document_id"] == document.id
        assert source["organization_id"] == str(document.organization_id)
        assert source["content"] == chunk["chunk_text"]
        assert source["embedding"] == embedding
    assert session.commits >= 1
    assert [row.document_id for row in session.added] == [document.id, document.id]


@pytest.mark.asyncio
async def test_get_embeddings_calls_embedding_service_with_cleaned_texts(monkeypatch):
    """m08 守卫：`_get_embeddings` 必须真正调用 `embedding_service.get_embeddings`。

    绕过服务直接造向量会让本用例 RED —— 无需真实 embedding 供应商。
    """
    calls: list[list[str]] = []
    vectors = [[0.11, 0.12], [0.21, 0.22], [0.31, 0.32]]

    async def spy(texts):
        calls.append(list(texts))
        return vectors

    monkeypatch.setattr(doc_processor_mod.embedding_service, "get_embeddings", spy)

    result = await DocumentProcessor()._get_embeddings(["hello", "", "world\nnext"])

    assert calls == [["hello", " ", "world next"]], (
        "必须把清洗后的文本（空文本→空格、换行→空格）传给 embedding_service"
    )
    assert result == vectors, "必须原样返回 embedding_service 的向量"


# ── B1：RAG 管线 lru_cache 隔离（本地证明，无网络）────────────────────


def test_rag_pipeline_cache_reset_drops_cached_external_client(monkeypatch):
    """B1 本地证明：清缓存后，先前缓存的“带外部 LLM 客户端”管线必须被丢弃。

    模拟同一 pytest 进程里更早的 API 测试缓存了 `AsyncOpenAI(https://api.deepseek.com)`
    的管线；E2E 的隔离顺序是「先安装 None 构建器，再 cache_clear」，新建管线必须
    `openai_client is None`。没有 cache_clear 时 `get_rag_pipeline()` 会返回旧管线
    （本用例 RED）。
    """
    import app.dependencies as deps_mod

    sentinel = object()
    try:
        monkeypatch.setattr(deps_mod, "_build_openai_client", lambda: sentinel)
        monkeypatch.setattr(deps_mod, "_build_rerank_client", lambda: None)
        deps_mod.get_rag_pipeline.cache_clear()
        stale = deps_mod.get_rag_pipeline()
        assert stale.openai_client is sentinel, "前置：缓存中的管线携带外部客户端"
        assert deps_mod.get_rag_pipeline() is stale

        # E2E 隔离顺序：先安装 None 构建器，再清缓存。
        monkeypatch.setattr(deps_mod, "_build_openai_client", lambda: None)
        deps_mod.get_rag_pipeline.cache_clear()
        fresh = deps_mod.get_rag_pipeline()
        assert fresh is not stale, "清缓存后必须重建，不得复用旧的真实客户端管线"
        assert fresh.openai_client is None
    finally:
        deps_mod.get_rag_pipeline.cache_clear()


# ── M1：真实 Redis 锁路径记录（本地可观测）───────────────────────────


class _FakeInnerRedis:
    plain = "plain-attribute"

    def __init__(self) -> None:
        self.exists_calls = 0

    async def set(self, key, value, nx=False, ex=None):
        return True

    async def exists(self, key):
        self.exists_calls += 1
        return 0


@pytest.mark.asyncio
async def test_recording_redis_proxy_records_lock_acquisition():
    """M1 守卫：记录代理必须透传真实命令，且锁获取断言可识别 SETNX 成功。"""
    events: list[tuple[str, tuple, dict, object]] = []
    inner = _FakeInnerRedis()
    proxy = _RecordingRedisClient(inner, events)

    assert await proxy.set("doc:d1:processing", "owner|token|deadline", nx=True, ex=180) is True
    assert await proxy.exists("doc:d1:processing") == 0
    assert proxy.plain == "plain-attribute", "非可调用属性必须透传"

    set_event = events[0]
    assert set_event[0] == "set"
    assert set_event[1][0] == "doc:d1:processing"
    assert set_event[2] == {"nx": True, "ex": 180}
    assert set_event[3] is True
    assert _lock_acquired_via_real_redis(events, "d1") is True
    assert _lock_acquired_via_real_redis(events, "d2") is False


@pytest.mark.asyncio
async def test_wait_redis_key_absent_polls_until_deleted():
    class _FakeRedis:
        def __init__(self) -> None:
            self.responses = [1, 0]
            self.calls = 0

        async def exists(self, key: str) -> int:
            self.calls += 1
            return self.responses.pop(0) if self.responses else 0

    fake = _FakeRedis()

    assert await _wait_redis_key_absent(fake, "doc:d1:processing", timeout_seconds=1.0) is True
    assert fake.calls >= 2, "第一次仍存在时必须继续轮询"


# ── 清理读回：consumer group（本地 fake admin）───────────────────────


class _FakeGroupAdmin:
    def __init__(self, responses: list[list[tuple[str, str]]]) -> None:
        self._responses = list(responses)
        self.closed = False

    async def start(self) -> None:
        return None

    async def list_consumer_groups(self):
        if len(self._responses) > 1:
            return self._responses.pop(0)
        return self._responses[0]

    async def close(self) -> None:
        self.closed = True


@pytest.mark.asyncio
async def test_consumer_group_absent_helper_true_when_removed(monkeypatch):
    fake = _FakeGroupAdmin([[("b35-group", "consumer")], [("other", "consumer")]])
    monkeypatch.setattr(e2e_mod, "_kafka_ready", lambda: True)
    monkeypatch.setattr(e2e_mod, "AIOKafkaAdminClient", lambda **kwargs: fake)

    result = await _consumer_group_absent_best_effort(
        ["localhost:9092"], "b35-group", timeout_seconds=2.0, poll_interval=0.01
    )

    assert result is True
    assert fake.closed is True


@pytest.mark.asyncio
async def test_consumer_group_absent_helper_false_while_present_and_none_when_unreachable(
    monkeypatch,
):
    fake = _FakeGroupAdmin([[("b35-group", "consumer")]])
    monkeypatch.setattr(e2e_mod, "_kafka_ready", lambda: True)
    monkeypatch.setattr(e2e_mod, "AIOKafkaAdminClient", lambda **kwargs: fake)

    present = await _consumer_group_absent_best_effort(
        ["localhost:9092"], "b35-group", timeout_seconds=0.01, poll_interval=0.001
    )
    assert present is False
    assert fake.closed is True

    monkeypatch.setattr(e2e_mod, "_kafka_ready", lambda: False)
    assert await _consumer_group_absent_best_effort(["localhost:9092"], "b35-group") is None


def test_consumer_group_absence_problem_strict_in_ci():
    assert _consumer_group_absence_problem(None, require=True, platform_name="linux") is not None
    assert _consumer_group_absence_problem(None, require=True, platform_name="win32") is None
    assert _consumer_group_absence_problem(True, require=True, platform_name="linux") is None


def _call_names(source: str) -> list[str]:
    """AST 解析源码，返回所有 Call 的虚线名（注释/字符串中的同名文本不产生 Call）。"""
    tree = ast.parse(textwrap.dedent(source))
    names: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        parts: list[str] = []
        func = node.func
        while isinstance(func, ast.Attribute):
            parts.append(func.attr)
            func = func.value
        if isinstance(func, ast.Name):
            parts.append(func.id)
        if parts:
            names.append(".".join(reversed(parts)))
    return names


def _has_no_client_assertion(source: str) -> bool:
    """源码中是否存在 `*.openai_client is None` 的 assert（AST 级，忽略注释/字符串）。"""
    tree = ast.parse(textwrap.dedent(source))
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assert) or not isinstance(node.test, ast.Compare):
            continue
        left = node.test.left
        if not (isinstance(left, ast.Attribute) and left.attr == "openai_client"):
            continue
        if any(
            isinstance(op, ast.Is) and isinstance(value, ast.Constant) and value.value is None
            for op, value in zip(node.test.ops, node.test.comparators, strict=False)
        ):
            return True
    return False


def _assert_e2e_isolation_source(source: str) -> None:
    """AST-aware 静态守卫（B1/M1）：注释或字符串里的同名文本不能冒充真实调用。"""
    call_names = _call_names(source)
    assert call_names.count("deps_mod.get_rag_pipeline.cache_clear") >= 2, (
        "E2E 必须在构造前与 finally 中各清一次 get_rag_pipeline 的 lru_cache"
    )
    assert _has_no_client_assertion(source), "E2E 必须断言构造出的管线没有真实 LLM 客户端"
    assert call_names.count("_reset_pipeline_process_singletons") >= 2, (
        "E2E 必须在开始与 finally 中重置进程级 ES/Redis/DB 单例"
    )
    assert "_lock_acquired_via_real_redis" in call_names, (
        "E2E 必须断言文档锁由真实 Redis 客户端获取"
    )


def test_e2e_test_clears_rag_pipeline_cache_and_resets_singletons():
    """静态调用点守卫（B1/M1）：删除 E2E 的缓存清理或单例重置会让本用例 RED。"""
    _assert_e2e_isolation_source(inspect.getsource(e2e_mod.test_kafka_worker_document_pipeline_e2e))


def test_e2e_isolation_guard_ignores_comment_and_string_mentions():
    """负例：仅出现在注释/字符串里的调用文本不得满足守卫（防 count() 被文本糊弄）。"""
    fake_source = """
async def fake_e2e(monkeypatch):
    # deps_mod.get_rag_pipeline.cache_clear()
    # _reset_pipeline_process_singletons()
    # _lock_acquired_via_real_redis(events, "doc")
    marker = (
        "deps_mod.get_rag_pipeline.cache_clear() and "
        "_reset_pipeline_process_singletons()"
    )
    assert pipeline.openai_client == None  # noqa: E711
    return None
"""
    with pytest.raises(AssertionError):
        _assert_e2e_isolation_source(fake_source)


@pytest.mark.asyncio
async def test_reset_process_singletons_discards_es_redis_db_clients(monkeypatch):
    """M1 本地行为守卫：重置必须丢弃 ES/Redis 客户端并 dispose DB 引擎。"""
    import app.core.elasticsearch as es_mod

    closed: list[bool] = []

    async def fake_close_redis() -> None:
        closed.append(True)

    class _FakeEngine:
        def __init__(self) -> None:
            self.disposed = 0

        async def dispose(self) -> None:
            self.disposed += 1

    fake_engine = _FakeEngine()
    es_mod._holder._client = object()
    monkeypatch.setattr(e2e_mod, "close_redis", fake_close_redis)
    monkeypatch.setattr(e2e_mod, "db_engine", fake_engine)

    await _reset_pipeline_process_singletons()

    assert es_mod._holder._client is None
    assert closed == [True]
    assert fake_engine.disposed == 1


# ── CI 回归（PR #799）：aiokafka committed() 返回形状 ─────────────────


def test_committed_offset_value_normalizes_none_int_and_object_shapes():
    """committed() 在 CI 返回 int；本地/替身可能返回对象或 None。"""
    assert _committed_offset_value(None) is None
    assert _committed_offset_value(0) == 0
    assert _committed_offset_value(7) == 7
    assert _committed_offset_value(SimpleNamespace(offset=9)) == 9
    assert _committed_offset_value(SimpleNamespace(offset="11")) == 11
    assert _committed_offset_value(SimpleNamespace(offset=None)) is None
    assert _committed_offset_value(True) is None


@pytest.mark.asyncio
async def test_wait_commit_accepts_int_offset_shape():
    """CI 回归：committed() 返回 int 时 `_wait_commit` 不得抛 AttributeError。"""

    class _IntCommittedConsumer:
        def __init__(self) -> None:
            self._values = [0, 5]

        async def committed(self, tp):
            if len(self._values) > 1:
                return self._values.pop(0)
            return self._values[0]

    # 第一次返回 0（未到期望）→ 轮询；第二次返回 5（= offset+1）→ 通过。
    await _wait_commit(_IntCommittedConsumer(), "b35-topic", 0, 5)


@pytest.mark.asyncio
async def test_wait_commit_accepts_object_offset_shape():
    """兼容带 .offset 的对象形状（旧替身/其它版本）。"""

    class _ObjectCommittedConsumer:
        async def committed(self, tp):
            return SimpleNamespace(offset=5)

    await _wait_commit(_ObjectCommittedConsumer(), "b35-topic", 0, 5)

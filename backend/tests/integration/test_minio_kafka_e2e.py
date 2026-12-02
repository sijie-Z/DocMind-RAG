"""批次三十三：真实 MinIO / Kafka E2E（CI services 提供真实服务）。

## 覆盖范围（``RUN_INTEGRATION=1`` 门控）

1. **MinIO 存储往返**：通过生产 ``app.core.minio_client.MinioClient`` 完成
   bucket 懒创建 → put → get → stat → presign（HTTP 实际下载）→ remove；
   断言字节往返与删除后对象不存在。
2. **S3 连接器真实同步**：真实 MinIO bucket/prefix + 真实 ``ConnectorService``
   同步链（fake uploader/processor，文档处理链不在本批范围）：
   - 首次同步创建 item + Document + Job（不下载非文本对象）；
   - 第二次同步 ETag 未变 → unchanged 且**零 get_object**（不重下）；
   - 修改一个对象 → **只重抓该对象**；
   - 删除对象 → item 标记 ``not_in_s3``（``not_found``），文档保留。
3. **Kafka 往返 smoke**：真实 broker 上唯一 topic 的 producer→consumer 往返
   （生产 ``KafkaProducerClient`` + aiokafka consumer），不启动完整 worker。
4. **CI 哨兵**：``REQUIRE_MINIO_KAFKA=1`` 时断言服务真实可达——防止 CI 上
   服务缺失导致整组测试「静默 skip 而全绿」。

## 跳过语义

- 三个 E2E 用例：未设置 ``RUN_INTEGRATION=1`` 时逐用例 skip；设置了但服务不可达/
  凭据未配置时同样 skip 并给出明确原因；
- **CI 哨兵不经过 RUN_INTEGRATION 门**：只要 ``REQUIRE_MINIO_KAFKA=1``，即使
  ``RUN_INTEGRATION`` 漏设，MinIO/Kafka/连接器私网 endpoint/数据库 schema 任一
  不可用都必须 **failed**，杜绝 CI 全组静默 skip 假绿。

## 资源纪律

- bucket/object/prefix/topic 名全部带 ``uuid4`` 后缀；只创建、清理**自己**的
  资源；所有清理在 ``finally`` 中执行（失败路径同样清理），且只删除本用例
  创建的 bucket/topic 与数据库行；清理失败写 warning 日志（绝不静默吞掉）。
- SQLite/MySQL 兼容：本地可用 ``DATABASE_URL=sqlite+aiosqlite:///...`` 跑
  （自动 ``create_all``）；CI 用已迁移的 MySQL（缺表则 skip）。
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import ipaddress
import json
import logging
import os
import socket
import sys
import urllib.request
import uuid
from collections.abc import Awaitable, Callable
from datetime import timedelta
from urllib.parse import urlsplit

import pytest
import pytest_asyncio
from aiokafka import AIOKafkaConsumer
from aiokafka.admin import AIOKafkaAdminClient, NewTopic
from cryptography.fernet import Fernet
from minio import Minio
from minio.error import S3Error
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

import app.models  # noqa: F401  # 注册全部表供 create_all（SQLite 本地路径）
import app.services.connector_service as cs_mod
from app.core.config import settings
from app.core.database import Base
from app.core.kafka_client import KafkaProducerClient
from app.core.minio_client import MinioClient
from app.models.document import Document, DocumentStatus
from app.models.knowledge_base import KnowledgeBase
from app.models.knowledge_job import KnowledgeProcessingJob
from app.models.knowledge_source import (
    ITEM_ACTIVE,
    ITEM_NOT_FOUND,
    SOURCE_SUCCESS,
    KnowledgeSource,
    KnowledgeSourceItem,
    KnowledgeSourceSyncRun,
)
from app.models.organization import Organization
from app.models.user import User
from app.services.audit_service import audit_service
from app.services.connector_s3 import build_default_s3_client
from app.services.connector_service import ITEM_ERROR_NOT_IN_S3, connector_service

logger = logging.getLogger(__name__)


def _require_integration() -> None:
    """单个 E2E 用例的 RUN_INTEGRATION 门（哨兵不经过此门）。"""
    if os.getenv("RUN_INTEGRATION") != "1":
        pytest.skip("需要真实 MinIO/Kafka（设置 RUN_INTEGRATION=1 并确保服务可达）")


# ── 服务探测 ─────────────────────────────────────────────────────────


def _minio_scheme() -> str:
    return "https" if settings.MINIO_SECURE else "http"


def _split_host_port(endpoint: str, default_port: int) -> tuple[str, int] | None:
    raw = endpoint if "://" in endpoint else f"http://{endpoint}"
    try:
        parts = urlsplit(raw)
        host = parts.hostname
        port = parts.port or default_port
    except ValueError:
        return None
    if not host:
        return None
    return host, port


def _tcp_reachable(host: str, port: int, timeout: float = 2.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _minio_ready() -> bool:
    host_port = _split_host_port(settings.MINIO_ENDPOINT, 9000)
    if host_port is None:
        return False
    host, port = host_port
    url = f"{_minio_scheme()}://{host}:{port}/minio/health/live"
    try:
        with urllib.request.urlopen(url, timeout=3) as resp:  # noqa: S310 - 测试内固定 http(s)
            return resp.status == 200
    except Exception:  # noqa: BLE001 - 健康探测失败即不可达
        return False


def _kafka_bootstrap_servers() -> list[str]:
    raw = settings.KAFKA_BOOTSTRAP_SERVERS
    if isinstance(raw, str):
        return [item.strip() for item in raw.split(",") if item.strip()]
    return [str(item) for item in raw]


def _kafka_ready() -> bool:
    for server in _kafka_bootstrap_servers():
        host_port = _split_host_port(server, 9092)
        if host_port is None:
            continue
        host, port = host_port
        if _tcp_reachable(host, port):
            return True
    return False


def _candidate_host_addresses() -> list[str]:
    """候选地址：环境覆盖 → 默认路由本机地址 → 主机名解析地址（去环回）。"""
    candidates: list[str] = []
    override = os.getenv("CONNECTOR_S3_E2E_HOST")
    if override:
        candidates.append(override.strip())
    for target in ("8.8.8.8", "1.1.1.1"):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.settimeout(1.0)
            sock.connect((target, 80))
            candidates.append(sock.getsockname()[0])
        except OSError:
            pass
        finally:
            sock.close()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, type=socket.SOCK_STREAM):
            candidates.append(str(info[4][0]))
    except OSError:
        pass

    unique: list[str] = []
    for candidate in candidates:
        if candidate and candidate not in unique:
            unique.append(candidate)
    return unique


def _connector_endpoint() -> str | None:
    """S3 连接器 endpoint：必须通过其 SSRF 校验（环回地址始终拒绝）。

    CI 的 MinIO service 发布在宿主机端口上，``MINIO_ENDPOINT=localhost:9000``
    无法被连接器接受（``localhost``/``127.0.0.1`` 按安全设计始终拒绝）。因此当
    配置主机是环回地址时，改用本机一个**非环回**地址访问同一端口（私网地址由
    ``CONNECTOR_S3_ALLOW_PRIVATE_ENDPOINTS=true`` 放行）。找不到可达地址则返回
    ``None``（本地无服务时用例 skip；CI 由哨兵用例报失败）。
    """
    host_port = _split_host_port(settings.MINIO_ENDPOINT, 9000)
    if host_port is None:
        return None
    host, port = host_port
    scheme = _minio_scheme()

    def _fmt(candidate: str) -> str:
        bracketed = f"[{candidate}]" if ":" in candidate else candidate
        return f"{scheme}://{bracketed}:{port}"

    try:
        configured_ip = ipaddress.ip_address(host)
    except ValueError:
        configured_ip = None

    if configured_ip is not None and not configured_ip.is_loopback:
        return _fmt(host) if _tcp_reachable(host, port) else None
    if configured_ip is None and host.lower() not in {"localhost", "::1"}:
        # 主机名非环回：交给连接器做 DNS 校验/固定；这里只确认端口可达。
        return _fmt(host) if _tcp_reachable(host, port) else None

    for candidate in _candidate_host_addresses():
        try:
            ip = ipaddress.ip_address(candidate)
        except ValueError:
            continue
        if ip.is_loopback or ip.is_link_local or ip.is_unspecified or ip.is_reserved:
            continue
        if _tcp_reachable(candidate, port):
            return _fmt(candidate)
    return None


async def _db_schema_problem() -> str | None:
    """CI 哨兵：connector E2E 所需 schema 必须存在（不能只验服务端口）。"""

    async def _check() -> str | None:
        engine = create_async_engine(settings.DATABASE_URL, poolclass=NullPool)
        try:
            async with engine.connect() as conn:
                if settings.DATABASE_URL.lower().startswith("sqlite"):
                    result = await conn.execute(
                        text(
                            "SELECT name FROM sqlite_master "
                            "WHERE type='table' AND name='knowledge_sources'"
                        )
                    )
                    found = result.scalar()
                else:
                    result = await conn.execute(
                        text(
                            "SELECT COUNT(*) FROM information_schema.tables "
                            "WHERE table_schema = DATABASE() "
                            "AND table_name = 'knowledge_sources'"
                        )
                    )
                    found = int(result.scalar() or 0)
            if not found:
                return "数据库缺少 knowledge_sources 表（connector E2E 前置未满足）"
            return None
        finally:
            await engine.dispose()

    try:
        return await asyncio.wait_for(_check(), timeout=8)
    except Exception as exc:  # noqa: BLE001 - 哨兵只返回有界原因
        return f"数据库不可达/检查失败（{type(exc).__name__}）"


def _require_minio_env() -> None:
    if not settings.MINIO_ACCESS_KEY or not settings.MINIO_SECRET_KEY:
        pytest.skip("MINIO_ACCESS_KEY/MINIO_SECRET_KEY 未配置（无法连接真实 MinIO）")
    if not _minio_ready():
        pytest.skip(f"MinIO 不可达（{settings.MINIO_ENDPOINT}）")


def _fresh_raw_client() -> Minio:
    return Minio(
        settings.MINIO_ENDPOINT,
        access_key=settings.MINIO_ACCESS_KEY,
        secret_key=settings.MINIO_SECRET_KEY,
        secure=settings.MINIO_SECURE,
        region=settings.MINIO_REGION,
    )


def _cleanup_bucket(raw: Minio, bucket: str) -> None:
    """只清理本测试创建的 bucket；任何清理失败记录日志，绝不静默。"""
    try:
        objects = list(raw.list_objects(bucket, recursive=True))
    except Exception:  # noqa: BLE001 - 清理失败不改变测试结论，但必须留痕
        logger.warning("清理 bucket=%s 时列举对象失败", bucket, exc_info=True)
        objects = []
    for obj in objects:
        try:
            raw.remove_object(bucket, obj.object_name)
        except Exception:  # noqa: BLE001
            logger.warning(
                "清理对象失败 bucket=%s object=%s", bucket, obj.object_name, exc_info=True
            )
    try:
        raw.remove_bucket(bucket)
    except Exception:  # noqa: BLE001
        logger.warning("清理 bucket 失败 bucket=%s", bucket, exc_info=True)


async def _delete_topic_best_effort(admin: AIOKafkaAdminClient, topic: str) -> None:
    """删除本测试创建的 topic；失败记录日志（Windows 本地 broker 会因 rename 退出）。"""
    try:
        await asyncio.wait_for(admin.delete_topics([topic], timeout_ms=10_000), timeout=15)
    except Exception:  # noqa: BLE001
        logger.warning("清理 Kafka topic 失败 topic=%s", topic, exc_info=True)


async def _topic_absent_best_effort(
    bootstrap: list[str],
    topic: str,
    *,
    timeout_seconds: float = 10.0,
    poll_interval: float = 0.5,
) -> bool | None:
    """清理后验证 topic 已不存在：True=不存在，False=仍存在，None=broker 不可达。

    CI（Linux）broker 在删除后仍存活，断言会实际执行；本地 Windows 的 Kafka 在
    topic 删除时会自行退出（平台限制），此时返回 None，由调用方记录 warning。
    """
    if not _kafka_ready():
        return None
    admin = AIOKafkaAdminClient(bootstrap_servers=bootstrap, request_timeout_ms=10_000)
    try:
        await asyncio.wait_for(admin.start(), timeout=20)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(0.1, timeout_seconds)
        while True:
            topics = await asyncio.wait_for(admin.list_topics(), timeout=15)
            if topic not in topics:
                return True
            if loop.time() >= deadline:
                return False
            await asyncio.sleep(poll_interval)
    except Exception:  # noqa: BLE001 - broker 不可达/查询失败按未知处理并留痕
        logger.warning("检查 Kafka topic 是否删除失败 topic=%s", topic, exc_info=True)
        return None
    finally:
        try:
            await asyncio.wait_for(admin.close(), timeout=10)
        except Exception:  # noqa: BLE001
            logger.warning("关闭 Kafka 校验 admin 失败", exc_info=True)


def _topic_absence_problem(
    topic_absent: bool | None,
    *,
    require: bool | None = None,
    platform_name: str | None = None,
) -> str | None:
    """CI 严格性判定：REQUIRE=1 且非 Windows 时，broker 不可达即失败。

    Windows 本地 Kafka 删除 topic 会触发平台自身的 broker 退出，此场景降级为
    warning（测试断言在清理前已完成）；Linux CI 必须满足「broker 存活且 topic
    已删除」。
    """
    if require is None:
        require = os.getenv("REQUIRE_MINIO_KAFKA") == "1"
    if platform_name is None:
        platform_name = sys.platform
    if topic_absent is None and require and platform_name != "win32":
        return "清理后 Kafka broker 不可达，无法验证 topic 删除（CI 要求 broker 存活）"
    return None


async def _run_e2e_with_bucket_cleanup(
    raw: Minio, bucket: str, body: Callable[[], Awaitable[None]]
) -> None:
    """E2E 的 bucket 清理唯一调用点。

    E2E 用例把主体放进 ``body``，由本函数在 finally 中清理**唯一 bucket**。
    fake 调用点单测 monkeypatch ``_cleanup_bucket`` 并驱动本函数，删除这个
    finally 会让单测变红；E2E 用例结束后还会断言 bucket 确实不存在。
    """
    try:
        await body()
    finally:
        _cleanup_bucket(raw, bucket)


async def _source_exists(maker, source_id: str) -> bool:
    async with maker() as db:
        row = await db.execute(select(KnowledgeSource.id).where(KnowledgeSource.id == source_id))
        return row.scalar_one_or_none() is not None


# ── MinIO 存储 E2E ───────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_minio_storage_round_trip_and_lazy_bucket(monkeypatch):
    _require_integration()
    _require_minio_env()
    bucket = f"docmind-e2e-{uuid.uuid4().hex[:12]}"
    object_name = f"e2e/{uuid.uuid4().hex}.bin"
    payload = uuid.uuid4().bytes * 17
    monkeypatch.setattr(settings, "MINIO_BUCKET_NAME", bucket)
    client = MinioClient()  # 新实例：_bucket_checked=False，可验证懒创建
    raw = _fresh_raw_client()
    assert not raw.bucket_exists(bucket), "唯一 bucket 名不应已存在"

    async def _body() -> None:
        client.put_object(
            object_name,
            io.BytesIO(payload),
            len(payload),
            content_type="application/octet-stream",
        )
        # 懒创建：首次 put 触发 bucket_exists/make_bucket。
        assert raw.bucket_exists(bucket), "首次 put 应懒创建 bucket"

        response = client.get_object(object_name)
        try:
            round_trip = response.read()
        finally:
            response.close()
            response.release_conn()
        assert round_trip == payload, "get_object 必须返回上传的原始字节"

        stat = client.stat_object(object_name)
        assert stat.size == len(payload)
        assert stat.etag, "stat_object 应返回 ETag"

        presigned = client.get_presigned_url(object_name, expires=timedelta(minutes=5))
        with urllib.request.urlopen(presigned, timeout=10) as resp:  # noqa: S310
            assert resp.status == 200
            assert resp.read() == payload, "presigned GET 必须返回原始字节"

        client.remove_object(object_name)
        with pytest.raises(S3Error) as excinfo:
            client.stat_object(object_name)
        assert excinfo.value.code in {"NoSuchKey", "NoSuchObject", "NotFound"}

    await _run_e2e_with_bucket_cleanup(raw, bucket, _body)
    assert not raw.bucket_exists(bucket), "清理后测试 bucket 应已删除"


# ── S3 连接器 E2E（真实 MinIO）───────────────────────────────────────


class _CountingS3Client:
    """包装真实 S3ConnectorClient，统计 list/get 调用（证明增量真的没下载）。"""

    def __init__(self) -> None:
        self._inner = build_default_s3_client()
        self.list_calls = 0
        self.get_calls: list[str] = []

    async def list_objects(self, *args, **kwargs):
        self.list_calls += 1
        return await self._inner.list_objects(*args, **kwargs)

    async def get_object(self, endpoint, bucket, key, **kwargs):
        self.get_calls.append(key)
        return await self._inner.get_object(endpoint, bucket, key, **kwargs)


class _RecordingUploader:
    def __init__(self) -> None:
        self.calls: list[tuple[str, bytes, str]] = []

    async def __call__(self, object_name: str, data: bytes, content_type: str) -> None:
        self.calls.append((object_name, data, content_type))


@pytest_asyncio.fixture
async def db_factory(monkeypatch):
    """指向测试库的会话工厂；monkeypatch 连接器服务与审计。

    SQLite 本地运行时自动建表；MySQL（CI）要求已迁移，缺表则 skip。
    """
    is_sqlite = settings.DATABASE_URL.lower().startswith("sqlite")
    engine = create_async_engine(settings.DATABASE_URL, poolclass=NullPool)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    try:
        if is_sqlite:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
        else:
            async with engine.connect() as conn:
                exists = (
                    await conn.execute(
                        text(
                            "SELECT COUNT(*) FROM information_schema.tables "
                            "WHERE table_schema = DATABASE() AND table_name = 'knowledge_sources'"
                        )
                    )
                ).scalar()
            if not exists:
                pytest.skip("测试库未迁移（缺少 knowledge_sources 表）")

        monkeypatch.setattr(cs_mod, "AsyncSessionLocal", maker)
        monkeypatch.setattr(settings, "WEBHOOK_ENCRYPTION_KEY", Fernet.generate_key().decode())
        monkeypatch.setattr(settings, "CONNECTOR_S3_ALLOW_PRIVATE_ENDPOINTS", True)
        cs_mod._claimed_lock_tokens.clear()

        async def _noop_audit(**kwargs):
            return None

        monkeypatch.setattr(audit_service, "log_activity", _noop_audit)
        yield maker
    finally:
        cs_mod._claimed_lock_tokens.clear()
        await engine.dispose()


async def _seed_org_kb(maker) -> tuple[int, str, int, str]:
    suffix = uuid.uuid4().hex[:12]
    async with maker() as db:
        user = User(
            username=f"b33-{suffix}",
            email=f"b33-{suffix}@example.com",
            hashed_password="x",
            role="user",
            is_active=True,
        )
        db.add(user)
        await db.flush()
        org = Organization(name=f"b33-org-{suffix}", owner_id=user.id)
        db.add(org)
        await db.flush()
        kb = KnowledgeBase(
            id=str(uuid.uuid4()),
            organization_id=org.id,
            name=f"b33-kb-{suffix}",
            created_by=user.id,
        )
        db.add(kb)
        await db.flush()
        await db.commit()
        return org.id, kb.id, user.id, suffix


async def _delete_test_rows(maker, *, org_id: int, kb_id: str, user_id: int) -> None:
    async with maker() as db:
        documents = (
            (await db.execute(select(Document.id).where(Document.organization_id == org_id)))
            .scalars()
            .all()
        )
        if documents:
            await db.execute(
                delete(KnowledgeProcessingJob).where(
                    KnowledgeProcessingJob.document_id.in_(documents)
                )
            )
            await db.execute(delete(Document).where(Document.id.in_(documents)))
        await db.execute(
            delete(KnowledgeSourceSyncRun).where(KnowledgeSourceSyncRun.organization_id == org_id)
        )
        sources = (
            (
                await db.execute(
                    select(KnowledgeSource.id).where(KnowledgeSource.organization_id == org_id)
                )
            )
            .scalars()
            .all()
        )
        if sources:
            await db.execute(
                delete(KnowledgeSourceItem).where(KnowledgeSourceItem.source_id.in_(sources))
            )
            await db.execute(delete(KnowledgeSource).where(KnowledgeSource.id.in_(sources)))
        await db.execute(delete(KnowledgeBase).where(KnowledgeBase.id == kb_id))
        await db.execute(delete(Organization).where(Organization.id == org_id))
        await db.execute(delete(User).where(User.id == user_id))
        await db.commit()


async def _items_by_key(maker, source_id: str) -> dict[str, KnowledgeSourceItem]:
    async with maker() as db:
        rows = (
            (
                await db.execute(
                    select(KnowledgeSourceItem).where(KnowledgeSourceItem.source_id == source_id)
                )
            )
            .scalars()
            .all()
        )
        result: dict[str, KnowledgeSourceItem] = {}
        for row in rows:
            key = (row.normalized_url or "").split("/", 3)[-1]
            result[key] = row
        return result


async def _documents(maker, org_id: int) -> list[Document]:
    async with maker() as db:
        return list(
            (await db.execute(select(Document).where(Document.organization_id == org_id)))
            .scalars()
            .all()
        )


def _etag_of(data: bytes) -> str:
    return hashlib.md5(data, usedforsecurity=False).hexdigest()


@pytest.mark.asyncio
async def test_s3_connector_real_minio_lifecycle(db_factory):
    _require_integration()
    _require_minio_env()
    endpoint = _connector_endpoint()
    if endpoint is None:
        pytest.skip(
            "无法从本机找到可达的非环回地址访问 MinIO（连接器按设计拒绝 localhost/127.0.0.1）"
        )

    access_key = settings.MINIO_ACCESS_KEY
    secret_key = settings.MINIO_SECRET_KEY
    bucket = f"docmind-e2e-conn-{uuid.uuid4().hex[:10]}"
    prefix = f"src-{uuid.uuid4().hex[:8]}/"
    alpha_key = f"{prefix}alpha.md"
    beta_key = f"{prefix}beta.txt"
    ignored_key = f"{prefix}ignored.png"  # 非文本扩展名：应被过滤
    alpha_v1 = "# Alpha\n\nfirst version"
    beta_v1 = "Beta text v1"
    alpha_v2 = "# Alpha\n\nsecond version with more text"

    raw = _fresh_raw_client()
    seeded = {
        alpha_key: alpha_v1.encode(),
        beta_key: beta_v1.encode(),
        ignored_key: uuid.uuid4().bytes,
    }
    source_id: str | None = None

    async def _body() -> None:
        nonlocal source_id
        raw.make_bucket(bucket)
        for key, data in seeded.items():
            raw.put_object(bucket, key, io.BytesIO(data), len(data))
            if key != ignored_key:
                assert raw.stat_object(bucket, key).etag.strip('"') == _etag_of(data)

        org_id, kb_id, user_id, suffix = await _seed_org_kb(db_factory)
        try:
            async with db_factory() as db:
                source = await connector_service.create_source(
                    db,
                    org_id,
                    name=f"s3-e2e-{suffix}",
                    knowledge_base_id=kb_id,
                    urls=[],
                    interval_minutes=60,
                    enabled=True,
                    created_by=user_id,
                    source_type="s3",
                    s3_endpoint=endpoint,
                    s3_bucket=bucket,
                    s3_prefix=prefix,
                    s3_region="us-east-1",
                    s3_access_key=access_key,
                    s3_secret_key=secret_key,
                )
                source_id = source.id
            assert source_id

            uploader = _RecordingUploader()
            processed: list[tuple[str, int]] = []

            async def processor(document_id: str, job_id: int) -> object:
                processed.append((document_id, job_id))
                return True

            # 1) 首次同步：两个文本对象建 item + 文档；png 被过滤；内容/ETag 正确。
            client1 = _CountingS3Client()
            outcome1 = await connector_service.sync_source(
                source_id,
                s3_client=client1,
                uploader=uploader,
                processor=processor,
                advance_schedule=False,
            )
            assert outcome1.status == SOURCE_SUCCESS
            assert (outcome1.ok, outcome1.unchanged, outcome1.failed, outcome1.pruned) == (
                2,
                0,
                0,
                0,
            )
            assert sorted(client1.get_calls) == sorted([alpha_key, beta_key])
            assert client1.list_calls == 1
            assert len(uploader.calls) == 2
            uploaded = {name: data for name, data, _ in uploader.calls}
            assert alpha_v1.encode() in uploaded.values()
            assert beta_v1.encode() in uploaded.values()

            items1 = await _items_by_key(db_factory, source_id)
            assert set(items1) == {alpha_key, beta_key}
            assert all(item.status == ITEM_ACTIVE for item in items1.values())
            assert all(item.document_id for item in items1.values())
            assert items1[alpha_key].etag == _etag_of(alpha_v1.encode())
            assert items1[beta_key].etag == _etag_of(beta_v1.encode())
            alpha_doc_id = items1[alpha_key].document_id
            beta_doc_id = items1[beta_key].document_id
            assert alpha_doc_id != beta_doc_id

            documents1 = await _documents(db_factory, org_id)
            assert {doc.id for doc in documents1} == {alpha_doc_id, beta_doc_id}
            assert all(doc.status == DocumentStatus.PENDING for doc in documents1)
            async with db_factory() as db:
                jobs1 = (
                    (
                        await db.execute(
                            select(KnowledgeProcessingJob).where(
                                KnowledgeProcessingJob.document_id.in_([alpha_doc_id, beta_doc_id])
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
                assert len(jobs1) == 2
                assert all(job.trigger_type == "connector" for job in jobs1)

            # 2) 第二次同步：ETag 未变 → unchanged，且完全不下载。
            client2 = _CountingS3Client()
            outcome2 = await connector_service.sync_source(
                source_id,
                s3_client=client2,
                uploader=uploader,
                processor=processor,
                advance_schedule=False,
            )
            assert outcome2.status == SOURCE_SUCCESS
            assert (outcome2.ok, outcome2.unchanged, outcome2.failed, outcome2.pruned) == (
                2,
                2,
                0,
                0,
            )
            assert client2.get_calls == [], "ETag 未变时不得重新下载对象"
            assert len(uploader.calls) == 2, "unchanged 不得重新上传正文"
            items2 = await _items_by_key(db_factory, source_id)
            assert items2[alpha_key].document_id == alpha_doc_id
            assert items2[beta_key].document_id == beta_doc_id
            assert len(await _documents(db_factory, org_id)) == 2

            # 3) 只改一个对象 → 只重抓该对象。
            raw.put_object(bucket, alpha_key, io.BytesIO(alpha_v2.encode()), len(alpha_v2.encode()))
            client3 = _CountingS3Client()
            outcome3 = await connector_service.sync_source(
                source_id,
                s3_client=client3,
                uploader=uploader,
                processor=processor,
                advance_schedule=False,
            )
            assert outcome3.status == SOURCE_SUCCESS
            assert (outcome3.ok, outcome3.unchanged, outcome3.failed) == (2, 1, 0)
            assert client3.get_calls == [alpha_key], "只应重抓 ETag 变化的对象"
            assert len(uploader.calls) == 3
            assert uploader.calls[-1][1] == alpha_v2.encode()
            items3 = await _items_by_key(db_factory, source_id)
            assert items3[alpha_key].etag == _etag_of(alpha_v2.encode())
            assert items3[alpha_key].document_id != alpha_doc_id, "内容变化应生成新文档"
            assert items3[beta_key].document_id == beta_doc_id, "未变化对象文档不得替换"
            assert len(await _documents(db_factory, org_id)) == 3

            # 4) 删除对象 → item 标记 not_in_s3，文档保留。
            raw.remove_object(bucket, beta_key)
            beta_doc_before = items3[beta_key].document_id
            client4 = _CountingS3Client()
            outcome4 = await connector_service.sync_source(
                source_id,
                s3_client=client4,
                uploader=uploader,
                processor=processor,
                advance_schedule=False,
            )
            assert outcome4.status == SOURCE_SUCCESS
            assert (outcome4.ok, outcome4.unchanged, outcome4.failed, outcome4.pruned) == (
                1,
                1,
                0,
                1,
            )
            assert client4.get_calls == [], "剩余对象 ETag 未变，不应下载"
            items4 = await _items_by_key(db_factory, source_id)
            assert items4[beta_key].status == ITEM_NOT_FOUND
            assert items4[beta_key].error == ITEM_ERROR_NOT_IN_S3
            assert items4[beta_key].document_id == beta_doc_before, "下线不得清空文档游标"
            assert items4[alpha_key].status == ITEM_ACTIVE
            documents4 = await _documents(db_factory, org_id)
            assert beta_doc_before in {doc.id for doc in documents4}, "下线不得删除已生成文档"
        finally:
            if source_id is not None:
                try:
                    async with db_factory() as db:
                        await db.execute(
                            delete(KnowledgeSourceSyncRun).where(
                                KnowledgeSourceSyncRun.source_id == source_id
                            )
                        )
                        await db.execute(
                            delete(KnowledgeSourceItem).where(
                                KnowledgeSourceItem.source_id == source_id
                            )
                        )
                        await db.execute(
                            delete(KnowledgeSource).where(KnowledgeSource.id == source_id)
                        )
                        await db.commit()
                except Exception:  # noqa: BLE001 - 清理失败必须留痕
                    logger.warning("清理 source 相关 DB 行失败 source=%s", source_id, exc_info=True)
            if org_id is not None and kb_id is not None and user_id is not None:
                try:
                    await _delete_test_rows(db_factory, org_id=org_id, kb_id=kb_id, user_id=user_id)
                except Exception:  # noqa: BLE001
                    logger.warning("清理测试组织行失败 org=%s", org_id, exc_info=True)

    await _run_e2e_with_bucket_cleanup(raw, bucket, _body)

    assert not raw.bucket_exists(bucket), "清理后测试 bucket 应已删除"
    assert source_id is not None
    assert not await _source_exists(db_factory, source_id), "清理后测试 source 应已删除"


# ── Kafka 往返 smoke ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_kafka_producer_consumer_round_trip():
    _require_integration()
    if not _kafka_ready():
        pytest.skip(f"Kafka 不可达（{settings.KAFKA_BOOTSTRAP_SERVERS}）")

    bootstrap = _kafka_bootstrap_servers()
    topic = f"docmind-e2e-{uuid.uuid4().hex[:12]}"
    payload = {"source": "batch33-e2e", "id": uuid.uuid4().hex, "seq": 1}
    admin = AIOKafkaAdminClient(bootstrap_servers=bootstrap, request_timeout_ms=10_000)
    producer: KafkaProducerClient | None = None
    consumer: AIOKafkaConsumer | None = None
    try:
        await asyncio.wait_for(admin.start(), timeout=20)
        await asyncio.wait_for(
            admin.create_topics(
                [NewTopic(name=topic, num_partitions=1, replication_factor=1)],
                timeout_ms=15_000,
            ),
            timeout=20,
        )
        producer = KafkaProducerClient()
        consumer = AIOKafkaConsumer(
            topic,
            bootstrap_servers=bootstrap,
            group_id=f"docmind-e2e-{uuid.uuid4().hex[:12]}",
            auto_offset_reset="earliest",
            enable_auto_commit=False,
            consumer_timeout_ms=30_000,
        )
        await asyncio.wait_for(producer.start(), timeout=20)
        assert producer.producer is not None, "Kafka producer 未能启动"
        await asyncio.wait_for(consumer.start(), timeout=20)
        sent = await asyncio.wait_for(producer.send_message(topic, payload), timeout=15)
        assert sent is True
        message = await asyncio.wait_for(consumer.getone(), timeout=30)
        assert json.loads(message.value.decode("utf-8")) == payload
    finally:
        if consumer is not None:
            try:
                await asyncio.wait_for(consumer.stop(), timeout=10)
            except Exception:  # noqa: BLE001 - 清理失败必须留痕
                logger.warning("停止 Kafka consumer 失败", exc_info=True)
        if producer is not None:
            try:
                await asyncio.wait_for(producer.stop(), timeout=10)
            except Exception:  # noqa: BLE001
                logger.warning("停止 Kafka producer 失败", exc_info=True)
        await _delete_topic_best_effort(admin, topic)
        try:
            # aiokafka 的 AdminClient 只有 close()，没有 stop()（清理冒烟暴露）。
            await asyncio.wait_for(admin.close(), timeout=10)
        except Exception:  # noqa: BLE001
            logger.warning("关闭 Kafka admin 失败", exc_info=True)

    # 清理调用点证据：CI（Linux）broker 删除后仍存活，此断言强制执行；
    # 本地 Windows Kafka 删除 topic 会自行退出（平台限制），退化为 warning。
    topic_absent = await _topic_absent_best_effort(bootstrap, topic)
    problem = _topic_absence_problem(topic_absent)
    if problem is not None:
        pytest.fail(problem)
    elif topic_absent is None:
        # 非 CI / Windows：记录平台限制，不误报。
        logger.warning(
            "清理后 Kafka broker 不可达，跳过 topic 不存在断言"
            "（Windows 本地 Kafka 删除 topic 会退出；Linux CI 会强制执行）"
        )
    else:
        assert topic_absent, "清理后测试 topic 应已删除"


# ── CI 哨兵：不经过 RUN_INTEGRATION 门，REQUIRE=1 时服务缺失必须失败 ───


@pytest.mark.asyncio
async def test_ci_services_not_silently_skipped():
    """哨兵独立于 RUN_INTEGRATION：CI 设置 REQUIRE_MINIO_KAFKA=1 时必须真实可达。

    该用例刻意**不使用** ``_require_integration()``：即使 CI 漏设
    ``RUN_INTEGRATION``，只要探针要求存在，服务/DB 缺失就必须 failed 而不是 skip。
    """
    if os.getenv("REQUIRE_MINIO_KAFKA") != "1":
        pytest.skip("REQUIRE_MINIO_KAFKA 未设置（本地运行允许服务缺失时 skip）")

    problems: list[str] = []
    if not settings.MINIO_ACCESS_KEY or not settings.MINIO_SECRET_KEY:
        problems.append("MINIO_ACCESS_KEY/MINIO_SECRET_KEY 未配置")
    if not _minio_ready():
        problems.append(f"MinIO 健康检查不可达（{settings.MINIO_ENDPOINT}）")
    if _connector_endpoint() is None:
        problems.append(
            "找不到可达的非环回地址供 S3 连接器访问 MinIO（CI 需要把 9000 发布到宿主机）"
        )
    if not _kafka_ready():
        problems.append(f"Kafka broker 不可达（{settings.KAFKA_BOOTSTRAP_SERVERS}）")
    db_problem = await _db_schema_problem()
    if db_problem is not None:
        problems.append(db_problem)
    assert not problems, "REQUIRE_MINIO_KAFKA=1，但 CI 所需真实服务/数据库不可用：" + "；".join(
        problems
    )

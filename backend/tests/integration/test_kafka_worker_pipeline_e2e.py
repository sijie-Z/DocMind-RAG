"""批次三十五：Kafka → worker → Elasticsearch 文档处理链真实 E2E。

## 覆盖范围（``RUN_INTEGRATION=1`` + 服务可达门控）

一条真实链路：**生产消息 → 真实 ``AIOKafkaConsumer`` → 真实
``worker.consumer.run_consume_loop`` → 真实 ``DocumentProcessor.process`` →
真实 MinIO 下载/解析/分块 → 真实 ES 索引 → 文档/任务终态。**

- 唯一 org/user/KB/document/job（uuid 后缀），文档 ``PENDING``、job ``QUEUED``；
- 文本对象写入真实 MinIO 的 ``documents/{org}/{uuid}.txt``（``minio_client``）；
- 唯一 Kafka topic（admin 创建、1 分区）与唯一 consumer group；生产消息格式与
  ``api/v1/endpoints/documents.py`` 一致（``document_id/organization_id/job_id/
  file_path/filename/file_type/action/parse_profile``）；
- **唯一替身是 embedding**：``embedding_service.get_embeddings`` 替换为确定性
  本地向量（维度 = ``settings.VECTOR_DIMENSION``），记录每次调用与文本；不访问
  外部 embedding 供应商。
- **无外部 LLM 调用**：``get_rag_pipeline`` 是 ``@lru_cache``——测试先安装
  ``None`` LLM 构建器、再清缓存，丢弃同进程更早 API 测试缓存的真实
  ``AsyncOpenAI(https://api.deepseek.com)`` 管线；测试结束再清一次。构造出的
  管线断言 ``openai_client is None``，图谱抽取走规则回退、摘要不触发。
- **进程级单例隔离**：ES/Redis/DB 客户端在每个新事件循环前重置（pytest-asyncio
  每用例新 loop；先例见 ``test_index_verification.py:94-98`` /
  ``test_api_surface_no_5xx.py:240-253``），避免 ``Event loop is closed`` 假故障。
- **真实 Redis 锁路径**：``doc_processor`` 的 ``get_redis`` 被记录代理包裹，断言
  ``doc:{id}:processing`` 锁确实由真实 Redis SETNX 获取（返回 True），成功后释放；
  排除"Redis 不可用被吞掉后无锁处理"的降级。
- 有界等待文档 ``INDEXED``、job ``SUCCESS``、consumer 提交偏移、ES 按
  org+document 过滤可检索到全部 chunk，并核对 chunk 字段/向量维度/content_length；
- 清理只针对测试自建资源（ES 文档、DB 行、MinIO 对象与唯一 bucket、Kafka
  topic 与 consumer group、测试组织的作用域 Redis 键），成功/失败路径都执行；
  清理与读回（bucket/object、DB 行、Redis 键、consumer group、topic、ES count）
  全部有界，不触碰共享 ``file-processing`` topic 的任何消息。

## 跳过语义

- 未设置 ``RUN_INTEGRATION=1`` 时 E2E 用例 skip；
- 设置了但 MySQL/Redis/ES/Kafka/MinIO 任一不可达/未迁移时 skip 并给出明确原因；
- **哨兵不经过 RUN_INTEGRATION 门**：``REQUIRE_MINIO_KAFKA=1`` 时缺任一
  pipeline 服务/表都必须 **failed**（防止 CI 全组静默 skip 假绿）。

## 权威执行环境

本机 Docker daemon 不可用，真实链路在本机 skip；CI 的 integration/nightly job
提供 MySQL/Redis/ES/Kafka/MinIO 全栈，是权威执行环境。
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import logging
import os
import random
import sys
import uuid
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Any

import pytest
import redis.asyncio as aioredis
from aiokafka import AIOKafkaConsumer, AIOKafkaProducer, TopicPartition
from aiokafka.admin import AIOKafkaAdminClient, NewTopic
from aiokafka.protocol.admin import DeleteGroupsRequest
from elasticsearch import AsyncElasticsearch
from minio.error import S3Error
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.core.database import engine as db_engine
from app.core.elasticsearch import _holder as es_holder
from app.core.elasticsearch import get_elasticsearch
from app.core.minio_client import minio_client
from app.core.redis import close_redis, get_redis
from app.models.document import Document, DocumentChunk, DocumentStatus, DocumentType
from app.models.knowledge_base import KnowledgeBase
from app.models.knowledge_job import KnowledgeJobStatus, KnowledgeProcessingJob
from app.models.organization import Organization
from app.models.user import User
from app.services.embedding_service import embedding_service
from app.worker import doc_processor as doc_processor_mod
from app.worker.consumer import run_consume_loop
from tests.integration.test_minio_kafka_e2e import (
    _cleanup_bucket,
    _fresh_raw_client,
    _kafka_bootstrap_servers,
    _kafka_ready,
    _minio_ready,
    _topic_absence_problem,
    _topic_absent_best_effort,
)

logger = logging.getLogger(__name__)

# 有界超时：CI 服务（ES/Kafka 组加入）可能较慢，但任何一步都不许无限等待。
_ASSIGNMENT_TIMEOUT_SECONDS = 30.0
_TERMINAL_TIMEOUT_SECONDS = 120.0
_COMMIT_TIMEOUT_SECONDS = 30.0
_E2E_OVERALL_TIMEOUT_SECONDS = 180.0
_PIPELINE_PROBE_TIMEOUT_SECONDS = 8.0
_ES_CALL_TIMEOUT_SECONDS = 20.0
_KAFKA_CALL_TIMEOUT_SECONDS = 20.0
# 清理每一步都必须有界：进程级客户端/连接可能绑在已关闭的事件循环上。
_CLEANUP_TASK_TIMEOUT_SECONDS = 15.0
_CLEANUP_DB_TIMEOUT_SECONDS = 30.0
_CLEANUP_REDIS_TIMEOUT_SECONDS = 10.0
_CLEANUP_MINIO_TIMEOUT_SECONDS = 30.0
_CLEANUP_READBACK_TIMEOUT_SECONDS = 10.0

# pipeline 需要的 MySQL 表；表缺失（未迁移）不允许静默 skip 到假绿。
_REQUIRED_TABLES = (
    "documents",
    "document_chunks",
    "knowledge_processing_jobs",
    "knowledge_bases",
    "organizations",
    "users",
)


def _require_integration() -> None:
    if os.getenv("RUN_INTEGRATION") != "1":
        pytest.skip("需要真实 MySQL/Redis/ES/Kafka/MinIO（设置 RUN_INTEGRATION=1 并确保服务可达）")


# ── 服务可达性探测（E2E 门控 + 哨兵共用）────────────────────────────


async def _mysql_pipeline_problem() -> str | None:
    """MySQL 可达且 pipeline 所需表存在；否则返回有界原因。"""
    url = settings.DATABASE_URL
    if "mysql" not in url.lower():
        return f"DATABASE_URL 不是 MySQL（pipeline E2E 需要真实 MySQL，当前 {url.split(':')[0]}）"
    engine = create_async_engine(url, poolclass=NullPool)
    try:

        async def _check() -> int:
            async with engine.connect() as conn:
                result = await conn.execute(
                    text(
                        "SELECT COUNT(*) FROM information_schema.tables "
                        "WHERE table_schema = DATABASE() "
                        "AND table_name IN ("
                        + ",".join(f"'{name}'" for name in _REQUIRED_TABLES)
                        + ")"
                    )
                )
                return int(result.scalar() or 0)

        found = await asyncio.wait_for(_check(), timeout=_PIPELINE_PROBE_TIMEOUT_SECONDS)
        if found != len(_REQUIRED_TABLES):
            return (
                f"MySQL 缺少 pipeline 所需表（{found}/{len(_REQUIRED_TABLES)} 张，"
                "需要先 alembic upgrade head）"
            )
        return None
    except Exception as exc:  # noqa: BLE001 - 探测失败即不可用，原因有界
        return f"MySQL 不可达/检查失败（{type(exc).__name__}）"
    finally:
        with suppress(Exception):
            await engine.dispose()


async def _redis_pipeline_problem() -> str | None:
    client = aioredis.Redis(
        host=settings.REDIS_HOST,
        port=settings.REDIS_PORT,
        db=settings.REDIS_DB,
        password=settings.REDIS_PASSWORD,
        socket_connect_timeout=2,
        socket_timeout=2,
    )
    try:
        await asyncio.wait_for(client.ping(), timeout=_PIPELINE_PROBE_TIMEOUT_SECONDS)
        return None
    except Exception as exc:  # noqa: BLE001
        return f"Redis 不可达（{settings.REDIS_HOST}:{settings.REDIS_PORT}，{type(exc).__name__}）"
    finally:
        with suppress(Exception):
            close = getattr(client, "aclose", None) or client.close
            await close()


async def _es_pipeline_problem() -> str | None:
    client = AsyncElasticsearch(
        hosts=settings.ELASTICSEARCH_HOSTS,
        verify_certs=False,
        ssl_show_warn=False,
        request_timeout=3,
    )
    try:
        await asyncio.wait_for(client.info(), timeout=_PIPELINE_PROBE_TIMEOUT_SECONDS)
        return None
    except Exception as exc:  # noqa: BLE001
        return f"Elasticsearch 不可达（{settings.ELASTICSEARCH_HOSTS}，{type(exc).__name__}）"
    finally:
        with suppress(Exception):
            await client.close()


def _minio_pipeline_problem() -> str | None:
    if not settings.MINIO_ACCESS_KEY or not settings.MINIO_SECRET_KEY:
        return "MINIO_ACCESS_KEY/MINIO_SECRET_KEY 未配置"
    if not _minio_ready():
        return f"MinIO 健康检查不可达（{settings.MINIO_ENDPOINT}）"
    return None


def _kafka_pipeline_problem() -> str | None:
    if not _kafka_ready():
        return f"Kafka broker 不可达（{settings.KAFKA_BOOTSTRAP_SERVERS}）"
    return None


async def _pipeline_service_problems() -> list[str]:
    """pipeline E2E 所需的全部真实服务问题清单（空 = 全部就绪）。"""
    async_problems = await asyncio.gather(
        _mysql_pipeline_problem(),
        _redis_pipeline_problem(),
        _es_pipeline_problem(),
    )
    problems = [problem for problem in async_problems if problem]
    for problem in (_minio_pipeline_problem(), _kafka_pipeline_problem()):
        if problem:
            problems.append(problem)
    return problems


# ── 进程级单例隔离与真实 Redis 锁路径记录 ───────────────────────────


async def _reset_pipeline_process_singletons() -> None:
    """丢弃绑定到旧事件循环的 ES/Redis/DB 进程级客户端。

    pytest-asyncio 每个用例一个新事件循环；``AsyncElasticsearch``/Redis 连接
    以及 DB 连接池里指向上一个 loop 的连接被复用时，会抛与真实症状无关的
    ``RuntimeError: Event loop is closed``。先例：
    ``tests/integration/test_index_verification.py:94-98``（`_holder._client = None`）、
    ``tests/api/test_api_surface_no_5xx.py:240-253``（engine.dispose + close_redis）。

    旧 loop 已关闭，不能 `close()` 旧 ES 客户端（它自己会抛），只能丢弃引用。
    """
    es_holder._client = None
    with suppress(Exception):
        await close_redis()
    with suppress(Exception):
        await db_engine.dispose()


class _RecordingRedisClient:
    """透传真实 Redis 客户端并记录命令（证明锁走真实客户端，而非被吞掉降级）。"""

    def __init__(self, inner, events: list[tuple[str, tuple, dict, Any]]) -> None:
        self._inner = inner
        self._events = events

    def __getattr__(self, name):
        attribute = getattr(self._inner, name)
        if not callable(attribute):
            return attribute

        async def recorded(*args, **kwargs):
            result = await attribute(*args, **kwargs)
            self._events.append((name, args, dict(kwargs), result))
            return result

        return recorded


def _lock_acquired_via_real_redis(
    events: list[tuple[str, tuple, dict[str, Any], Any]], document_id: str
) -> bool:
    """文档处理锁是否由真实 Redis 成功 SETNX 获取（result is True）。"""
    key = f"doc:{document_id}:processing"
    return any(
        name == "set" and args and args[0] == key and kwargs.get("nx") is True and result is True
        for name, args, kwargs, result in events
    )


# ── 清理后读回（全部有界）────────────────────────────────────────────


async def _wait_redis_key_absent(
    redis_client,
    key: str,
    *,
    timeout_seconds: float = _CLEANUP_READBACK_TIMEOUT_SECONDS,
) -> bool:
    """有界等待 Redis 键消失；查询失败留痕并返回 False。"""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_seconds
    while loop.time() < deadline:
        try:
            exists = await asyncio.wait_for(
                redis_client.exists(key), timeout=_CLEANUP_REDIS_TIMEOUT_SECONDS
            )
        except Exception:  # noqa: BLE001 - 读回失败必须留痕，不静默当作已删
            logger.warning("Redis 键读回失败 key=%s", key, exc_info=True)
            return False
        if exists == 0:
            return True
        await asyncio.sleep(0.1)
    return False


async def _wait_db_rows_absent(
    maker,
    checks: list[tuple[Any, Any]],
    *,
    timeout_seconds: float = _CLEANUP_READBACK_TIMEOUT_SECONDS,
) -> bool:
    """有界等待 (model, id) 列表对应的 DB 行全部消失。"""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_seconds
    while loop.time() < deadline:
        try:
            async with maker() as db:
                remaining = [
                    (model, identifier)
                    for model, identifier in checks
                    if await db.get(model, identifier) is not None
                ]
        except Exception:  # noqa: BLE001
            logger.warning("DB 清理读回失败", exc_info=True)
            return False
        if not remaining:
            return True
        await asyncio.sleep(0.2)
    return False


async def _wait_minio_object_absent(
    raw,
    bucket: str | None,
    object_name: str | None,
    *,
    timeout_seconds: float = _CLEANUP_READBACK_TIMEOUT_SECONDS,
) -> bool:
    """有界等待 MinIO 对象消失（bucket 已删时 stat 抛 NoSuchBucket 也算消失）。"""
    if raw is None or not bucket or not object_name:
        return True
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_seconds
    while loop.time() < deadline:
        try:
            await asyncio.wait_for(
                asyncio.to_thread(raw.stat_object, bucket, object_name),
                timeout=_CLEANUP_MINIO_TIMEOUT_SECONDS,
            )
        except S3Error as exc:
            if exc.code in {"NoSuchKey", "NoSuchObject", "NotFound", "NoSuchBucket"}:
                return True
            logger.warning("MinIO 对象读回失败 object=%s code=%s", object_name, exc.code)
            return False
        except Exception:  # noqa: BLE001
            logger.warning("MinIO 对象读回失败 object=%s", object_name, exc_info=True)
            return False
        await asyncio.sleep(0.2)
    return False


async def _consumer_group_absent_best_effort(
    bootstrap: list[str],
    group_id: str,
    *,
    timeout_seconds: float = _CLEANUP_READBACK_TIMEOUT_SECONDS,
    poll_interval: float = 0.5,
) -> bool | None:
    """清理后验证 consumer group 已不再列出：True=消失，False=仍在，None=不可查。"""
    if not _kafka_ready():
        return None
    admin = AIOKafkaAdminClient(bootstrap_servers=bootstrap, request_timeout_ms=10_000)
    try:
        await asyncio.wait_for(admin.start(), timeout=20)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_seconds
        while True:
            groups = await asyncio.wait_for(admin.list_consumer_groups(), timeout=15)
            names = {entry[0] for entry in groups}
            if group_id not in names:
                return True
            if loop.time() >= deadline:
                return False
            await asyncio.sleep(poll_interval)
    except Exception:  # noqa: BLE001 - broker 不可达/查询失败按未知处理并留痕
        logger.warning("检查 Kafka consumer group 是否删除失败 group=%s", group_id, exc_info=True)
        return None
    finally:
        with suppress(Exception):
            await asyncio.wait_for(admin.close(), timeout=10)


def _consumer_group_absence_problem(
    absent: bool | None,
    *,
    require: bool | None = None,
    platform_name: str | None = None,
) -> str | None:
    """CI 严格性判定：REQUIRE=1 且非 Windows 时，broker 不可达即失败。"""
    if require is None:
        require = os.getenv("REQUIRE_MINIO_KAFKA") == "1"
    if platform_name is None:
        platform_name = sys.platform
    if absent is None and require and platform_name != "win32":
        return "清理后 Kafka broker 不可达，无法验证 consumer group 删除（CI 要求 broker 存活）"
    return None


# ── 确定性 embedding 替身 ────────────────────────────────────────────


def _deterministic_vector(text: str, dimension: int) -> list[float]:
    """由文本 sha256 派生的确定性、非零向量（同文本同向量，异文本异向量）。"""
    digest = hashlib.sha256(text.encode("utf-8")).digest()
    rng = random.Random(int.from_bytes(digest[:8], "big"))
    vector = [rng.uniform(-1.0, 1.0) for _ in range(dimension)]
    if not any(abs(value) > 1e-12 for value in vector):  # pragma: no cover - 概率极低
        vector[0] = 0.5
    return vector


def _pipeline_document_text(marker: str) -> str:
    """一段小而确定的 .txt 内容；< 1000 字符避免触发摘要 LLM 路径。"""
    paragraphs = [
        f"Batch 35 Kafka worker pipeline marker {marker}.",
        "DocMind worker E2E pipeline: Kafka consumer -> DocumentProcessor -> "
        "MinIO download -> parse -> chunk -> embedding stand-in -> Elasticsearch.",
        "This document is created by tests/integration/test_kafka_worker_pipeline_e2e.py "
        "and must be deleted by the test cleanup in both success and failure paths.",
        "合规条款示例：数据分级为三级，敏感数据必须加密存储并限制访问。",
    ]
    return "\n\n".join(paragraphs)


# ── 资源与清理（成功/失败路径唯一调用点）────────────────────────────


@dataclass
class _PipelineResources:
    """E2E 自建资源句柄；``_cleanup_pipeline_resources`` 只清理这里登记的对象。"""

    maker: Any = None
    es_client: Any = None
    raw_minio: Any = None
    bucket: str | None = None
    object_name: str | None = None
    admin: Any = None
    topic: str | None = None
    group_id: str | None = None
    producer: Any = None
    consumer: Any = None
    consume_task: asyncio.Task | None = None
    org_id: int | None = None
    kb_id: str | None = None
    user_id: int | None = None
    document_id: str | None = None
    job_id: int | None = None
    redis_client: Any = None
    minio_bucket_checked_before: bool = False
    metadata: dict = field(default_factory=dict)


async def _delete_pipeline_db_rows(
    maker,
    *,
    document_id: str | None,
    org_id: int | None,
    kb_id: str | None,
    user_id: int | None,
) -> None:
    """按 FK 安全顺序删除测试自建行：chunks → jobs → document → kb → org → user。"""
    if maker is None:
        return
    try:
        async with asyncio.timeout(_CLEANUP_DB_TIMEOUT_SECONDS):
            async with maker() as db:
                document_ids: list[str] = []
                if document_id:
                    document_ids.append(document_id)
                if org_id is not None:
                    rows = (
                        (
                            await db.execute(
                                select(Document.id).where(Document.organization_id == org_id)
                            )
                        )
                        .scalars()
                        .all()
                    )
                    document_ids.extend(row for row in rows if row not in document_ids)
                if document_ids:
                    await db.execute(
                        delete(DocumentChunk).where(DocumentChunk.document_id.in_(document_ids))
                    )
                    await db.execute(
                        delete(KnowledgeProcessingJob).where(
                            KnowledgeProcessingJob.document_id.in_(document_ids)
                        )
                    )
                    await db.execute(delete(Document).where(Document.id.in_(document_ids)))
                if org_id is not None:
                    # 兜底：本组织下若有未被文档列表覆盖的孤儿 job（唯一 org，安全）。
                    await db.execute(
                        delete(KnowledgeProcessingJob).where(
                            KnowledgeProcessingJob.organization_id == org_id
                        )
                    )
                if kb_id:
                    await db.execute(delete(KnowledgeBase).where(KnowledgeBase.id == kb_id))
                if org_id is not None:
                    await db.execute(delete(Organization).where(Organization.id == org_id))
                if user_id is not None:
                    await db.execute(delete(User).where(User.id == user_id))
                await db.commit()
    except Exception:  # noqa: BLE001 - 清理失败必须留痕，不改变测试结论
        logger.warning("清理 pipeline 测试 DB 行失败", exc_info=True)


async def _delete_es_document_chunks(
    es_client, document_id: str | None, org_id: int | None
) -> None:
    """按 document_id + organization_id 双重过滤删除本测试的 ES chunk。"""
    if es_client is None or not document_id:
        return
    query = {
        "bool": {
            "filter": [
                {"term": {"document_id": document_id}},
                {"term": {"organization_id": str(org_id)}},
            ]
        }
    }
    try:
        await asyncio.wait_for(
            es_client.delete_by_query(
                index=settings.ELASTICSEARCH_INDEX_NAME,
                query=query,
                refresh=True,
                conflicts="proceed",
            ),
            timeout=_ES_CALL_TIMEOUT_SECONDS,
        )
    except Exception:  # noqa: BLE001 - 索引可能未创建（失败路径）/ES 抖动
        logger.warning("清理 pipeline 测试 ES 文档失败 document_id=%s", document_id, exc_info=True)


async def _remove_minio_bucket_object(raw, bucket: str | None, object_name: str | None) -> None:
    """删除本测试对象与唯一 bucket；bucket 名带 uuid，绝不触碰共享 bucket。

    MinIO SDK 是同步客户端：放到线程里跑并加超时，清理不能挂死测试进程。
    """
    if raw is None or not bucket:
        return

    def _sync_delete() -> None:
        if object_name:
            try:
                raw.remove_object(bucket, object_name)
            except Exception:  # noqa: BLE001
                logger.warning(
                    "清理 pipeline 测试 MinIO 对象失败 object=%s", object_name, exc_info=True
                )
        _cleanup_bucket(raw, bucket)

    try:
        await asyncio.wait_for(
            asyncio.to_thread(_sync_delete), timeout=_CLEANUP_MINIO_TIMEOUT_SECONDS
        )
    except Exception:  # noqa: BLE001
        logger.warning("清理 pipeline 测试 MinIO bucket 失败 bucket=%s", bucket, exc_info=True)


async def _delete_kafka_topic_and_group(admin, topic: str | None, group_id: str | None) -> None:
    """删除本测试 consumer group 与 topic（best-effort，失败留痕）。"""
    if admin is None:
        return
    if group_id:
        try:
            # aiokafka 0.13 的 AdminClient 没有高层 delete_consumer_groups；
            # 用协议层 DeleteGroupsRequest（只删本测试的唯一 group）。
            response = await asyncio.wait_for(
                admin._send_to_controller(DeleteGroupsRequest([group_id])),
                timeout=_KAFKA_CALL_TIMEOUT_SECONDS,
            )
            for item in getattr(response, "results", []) or []:
                error_code = getattr(item, "error_code", 0)
                if error_code:
                    logger.warning(
                        "清理 Kafka consumer group 返回错误 group=%s error_code=%s",
                        group_id,
                        error_code,
                    )
        except Exception:  # noqa: BLE001
            logger.warning("清理 Kafka consumer group 失败 group=%s", group_id, exc_info=True)
    if topic:
        try:
            await asyncio.wait_for(admin.delete_topics([topic], timeout_ms=10_000), timeout=15)
        except Exception:  # noqa: BLE001
            logger.warning("清理 Kafka topic 失败 topic=%s", topic, exc_info=True)


async def _clear_pipeline_redis_keys(
    redis_client, document_id: str | None, org_id: int | None
) -> None:
    """删除本测试作用域的 Redis 键（文档锁/worker 存活键/图谱作用域）。"""
    if redis_client is None:
        return
    keys: list[str] = []
    if document_id:
        keys.append(f"doc:{document_id}:processing")
    if org_id is not None:
        keys.extend([f"rag:graph:{org_id}", f"rag:graph:docs:{org_id}"])
    keys.append(f"worker:{doc_processor_mod._WORKER_ID}:alive")
    try:
        await asyncio.wait_for(redis_client.delete(*keys), timeout=_CLEANUP_REDIS_TIMEOUT_SECONDS)
    except Exception:  # noqa: BLE001
        logger.warning("清理 pipeline 测试 Redis 键失败 keys=%s", keys, exc_info=True)


async def _cleanup_pipeline_resources(resources: _PipelineResources) -> None:
    """E2E 清理唯一实现：停循环/客户端 → Kafka → ES → MinIO → Redis → DB。"""
    task = resources.consume_task
    if task is not None:
        if not task.done():
            task.cancel()
        try:
            # 有界 await：已完成的任务也取回失败路径的异常；卡死的任务不能拖住清理。
            await asyncio.wait_for(task, timeout=_CLEANUP_TASK_TIMEOUT_SECONDS)
        except asyncio.CancelledError:
            pass
        except TimeoutError:
            logger.warning("停止 pipeline consume loop 超时（%ss）", _CLEANUP_TASK_TIMEOUT_SECONDS)
        except Exception:  # noqa: BLE001 - 失败路径的消费循环异常不阻断清理
            logger.warning("pipeline consume loop 退出时异常", exc_info=True)

    for label, client in (
        ("consumer", resources.consumer),
        ("producer", resources.producer),
    ):
        if client is None:
            continue
        try:
            await asyncio.wait_for(client.stop(), timeout=10)
        except Exception:  # noqa: BLE001
            logger.warning("停止 Kafka %s 失败", label, exc_info=True)

    await _delete_kafka_topic_and_group(resources.admin, resources.topic, resources.group_id)
    if resources.admin is not None:
        try:
            await asyncio.wait_for(resources.admin.close(), timeout=10)
        except Exception:  # noqa: BLE001
            logger.warning("关闭 Kafka admin 失败", exc_info=True)

    await _delete_es_document_chunks(resources.es_client, resources.document_id, resources.org_id)
    await _remove_minio_bucket_object(resources.raw_minio, resources.bucket, resources.object_name)
    await _clear_pipeline_redis_keys(
        resources.redis_client, resources.document_id, resources.org_id
    )
    await _delete_pipeline_db_rows(
        resources.maker,
        document_id=resources.document_id,
        org_id=resources.org_id,
        kb_id=resources.kb_id,
        user_id=resources.user_id,
    )
    # MinioClient 单例的懒检查标记可能被本测试的临时 bucket 置位；恢复原值，
    # 避免影响同进程后续用例对默认 bucket 的懒创建语义。
    with suppress(Exception):
        minio_client._bucket_checked = resources.minio_bucket_checked_before


async def _run_e2e_with_pipeline_cleanup(resources: _PipelineResources, body) -> None:
    """E2E 清理唯一调用点：成功与失败路径都必须在 finally 中清理自建资源。"""
    try:
        async with asyncio.timeout(_E2E_OVERALL_TIMEOUT_SECONDS):
            await body()
    finally:
        await _cleanup_pipeline_resources(resources)


# ── 真实链路准备与断言 ───────────────────────────────────────────────


@dataclass
class _SeededRows:
    org_id: int
    kb_id: str
    user_id: int
    document_id: str
    job_id: int
    filename: str
    object_name: str


async def _seed_pipeline_rows(maker, *, suffix: str, content_size: int) -> _SeededRows:
    """插入唯一 org/user/KB + PENDING 文档 + QUEUED job（与上传入口同口径）。"""
    async with maker() as db:
        user = User(
            username=f"b35-{suffix}",
            email=f"b35-{suffix}@example.com",
            hashed_password="x",
            role="user",
            is_active=True,
        )
        db.add(user)
        await db.flush()
        org = Organization(name=f"b35-org-{suffix}", owner_id=user.id)
        db.add(org)
        await db.flush()
        object_name = f"documents/{org.id}/{uuid.uuid4().hex}.txt"
        kb = KnowledgeBase(
            id=str(uuid.uuid4()),
            organization_id=org.id,
            name=f"b35-kb-{suffix}",
            created_by=user.id,
        )
        db.add(kb)
        await db.flush()
        filename = f"b35-{suffix}.txt"
        document = Document(
            id=str(uuid.uuid4()),
            filename=filename,
            file_path=object_name,
            file_size=content_size,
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
        job = KnowledgeProcessingJob(
            document_id=document.id,
            organization_id=org.id,
            trigger_type="upload",
            status=KnowledgeJobStatus.QUEUED,
            retry_count=0,
            local_fallback=False,
        )
        db.add(job)
        await db.flush()
        await db.commit()
        return _SeededRows(
            org_id=org.id,
            kb_id=kb.id,
            user_id=user.id,
            document_id=document.id,
            job_id=job.id,
            filename=filename,
            object_name=object_name,
        )


async def _wait_for_assignment(consumer, topic: str) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _ASSIGNMENT_TIMEOUT_SECONDS
    while loop.time() < deadline:
        if any(tp.topic == topic for tp in consumer.assignment()):
            return
        await asyncio.sleep(0.2)
    raise AssertionError(
        f"consumer 在 {_ASSIGNMENT_TIMEOUT_SECONDS}s 内未获得 topic {topic} 的分区分配"
    )


async def _read_pipeline_state(maker, document_id: str, job_id: int):
    async with maker() as db:
        document = await db.get(Document, document_id)
        job = await db.get(KnowledgeProcessingJob, job_id)
        if document is None:
            return None, None, (job.status if job else None)
        return document.status, document.parse_error, (job.status if job else None)


async def _wait_document_terminal(maker, document_id: str, job_id: int) -> None:
    """有界等待文档进入终态；FAILED 直接判测试失败并带出 parse_error。"""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _TERMINAL_TIMEOUT_SECONDS
    last_state = None
    while loop.time() < deadline:
        status, parse_error, job_status = await _read_pipeline_state(maker, document_id, job_id)
        last_state = (status, job_status)
        if status == DocumentStatus.FAILED:
            pytest.fail(f"文档处理进入 FAILED：parse_error={parse_error!r} job_status={job_status}")
        if status == DocumentStatus.INDEXED:
            return
        await asyncio.sleep(0.5)
    pytest.fail(f"文档在 {_TERMINAL_TIMEOUT_SECONDS}s 内未到 INDEXED（最后状态 {last_state}）")


def _committed_offset_value(committed) -> int | None:
    """把 aiokafka ``committed()`` 的不同返回形状归一为 int 偏移。

    CI 实测（PR #799）：aiokafka 的 ``AIOKafkaConsumer.committed(tp)`` 返回
    **int 偏移**（本地 0.13 源码同样返回 ``commit_map[partition].offset``），
    旧版本/替身可能返回带 ``.offset`` 的对象，未提交则返回 ``None``。三者都必须处理：

    - ``None`` → 未提交；
    - ``int`` → 该偏移（``bool`` 视为非法）；
    - 带 ``.offset`` 的对象 → 其偏移（``None``/非法值视为未提交）。
    """
    if committed is None or isinstance(committed, bool):
        return None
    if isinstance(committed, int):
        return committed
    offset = getattr(committed, "offset", None)
    if offset is None or isinstance(offset, bool):
        return None
    try:
        return int(offset)
    except (TypeError, ValueError):
        return None


async def _wait_commit(consumer, topic: str, partition: int, expected_offset: int) -> None:
    """有界等待 consumer 显式按条提交到 ``消息 offset + 1``。"""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _COMMIT_TIMEOUT_SECONDS
    tp = TopicPartition(topic, partition)
    last = None
    while loop.time() < deadline:
        committed = await asyncio.wait_for(consumer.committed(tp), timeout=10)
        last = _committed_offset_value(committed)
        if last is not None and last >= expected_offset:
            assert last == expected_offset, (
                f"consumer 提交越过/偏离预期：committed={last} expected={expected_offset}"
            )
            return
        await asyncio.sleep(0.2)
    pytest.fail(
        f"consumer 在 {_COMMIT_TIMEOUT_SECONDS}s 内未提交偏移（topic={topic} "
        f"expected={expected_offset} last_committed={last}）"
    )


async def _assert_pipeline_results(
    resources: _PipelineResources,
    *,
    marker: str,
    dimension: int,
    embedding_calls: list[list[str]],
    embedding_dims: list[list[int]],
    beats: list[float],
) -> None:
    """E2E 断言：DB 终态、ES 可检索 chunk、嵌入替身调用/维度、心跳。"""
    assert resources.es_client is not None
    assert resources.document_id and resources.job_id and resources.org_id is not None

    async with resources.maker() as db:
        document = await db.get(Document, resources.document_id)
        job = await db.get(KnowledgeProcessingJob, resources.job_id)
        assert document is not None, "文档行在成功路径上必须存在"
        assert job is not None, "job 行在成功路径上必须存在"
        assert document.status == DocumentStatus.INDEXED, document.status
        assert job.status == KnowledgeJobStatus.SUCCESS, job.status
        assert job.error_message is None
        assert job.finished_at is not None
        assert document.parsed_at is not None and document.indexed_at is not None
        chunk_count = int(document.chunk_count or 0)
        content_length = int(document.content_length or 0)

    es = resources.es_client
    index = settings.ELASTICSEARCH_INDEX_NAME
    await asyncio.wait_for(es.indices.refresh(index=index), timeout=_ES_CALL_TIMEOUT_SECONDS)
    query = {
        "bool": {
            "filter": [
                {"term": {"document_id": resources.document_id}},
                {"term": {"organization_id": str(resources.org_id)}},
            ]
        }
    }
    response = await asyncio.wait_for(
        es.search(index=index, query=query, size=50), timeout=_ES_CALL_TIMEOUT_SECONDS
    )
    sources = [hit["_source"] for hit in response["hits"]["hits"]]
    assert sources, "ES 中必须能按 org+document 过滤检索到 chunk"

    assert chunk_count == len(sources), (chunk_count, len(sources))
    assert 1 <= chunk_count <= 20, f"chunk 数不sane：{chunk_count}"
    assert sorted(src["chunk_index"] for src in sources) == list(range(len(sources)))
    assert content_length == sum(len(src["content"]) for src in sources) > 0

    for source in sources:
        assert source["document_id"] == document.id
        assert source["organization_id"] == str(resources.org_id)
        assert source["filename"] == document.filename
        assert source["chunk_id"]
        assert source["content"] and source["content"] == source["chunk_text"]
        embedding = source.get("embedding")
        assert isinstance(embedding, list) and len(embedding) == dimension, (
            f"ES chunk 向量维度异常：{type(embedding)} "
            f"{len(embedding) if isinstance(embedding, list) else 'n/a'} != {dimension}"
        )
        assert any(abs(value) > 1e-9 for value in embedding), "向量不得为零向量"

    assert marker in "\n".join(source["content"] for source in sources), (
        "上传文本里的唯一标记必须出现在 ES chunk 中"
    )
    # 全文检索腿（org 过滤下 match 也必须命中），证明内容不仅写入、还可检索。
    match_response = await asyncio.wait_for(
        es.search(
            index=index,
            query={
                "bool": {
                    "filter": [{"term": {"organization_id": str(resources.org_id)}}],
                    "must": [{"match": {"content": marker}}],
                }
            },
            size=5,
        ),
        timeout=_ES_CALL_TIMEOUT_SECONDS,
    )
    assert match_response["hits"]["hits"], "按唯一标记的全文检索必须命中该文档"

    # 嵌入替身：processor 的批量嵌入文本必须与 ES chunk 逐一对应（顺序 = chunk_index），
    # 返回向量维度必须等于 settings.VECTOR_DIMENSION。语义分块器也可能调用同一入口
    # （长文本时），因此按"调用记录中包含 processor 的批次"判定，而不是假设只调用一次。
    expected_batch = [
        source["content"].replace("\n", " ")
        for source in sorted(sources, key=lambda item: item["chunk_index"])
    ]
    assert embedding_calls, "嵌入替身必须被调用（未调用 = 真实/外部供应商或替换失效）"
    assert all(any(text.strip() for text in call) for call in embedding_calls)
    assert expected_batch in [list(call) for call in embedding_calls], (
        "processor 的批量嵌入文本必须与 ES chunk 一一对应"
    )
    assert embedding_dims, "嵌入替身必须记录返回向量维度"
    assert all(
        vector_dim == dimension for call_dims in embedding_dims for vector_dim in call_dims
    ), f"嵌入替身返回的每个向量维度都必须等于 {dimension}"
    assert any(len(call_dims) == chunk_count for call_dims in embedding_dims)
    assert len(beats) >= 3, f"心跳次数过少（{len(beats)}）：getmany 轮询与处理阶段边界都应刷新心跳"
    assert beats == sorted(beats), "心跳时间戳必须单调不减"


# ── 真实 E2E ─────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_kafka_worker_document_pipeline_e2e(monkeypatch):
    """生产消息 → aiokafka consumer → run_consume_loop → processor → ES 全链路。

    进程级隔离（B1/M1）：
    - 先重置 ES/Redis/DB 单例（pytest-asyncio 每用例新 loop，旧客户端跨 loop 复用
      会 `RuntimeError: Event loop is closed`；先例见
      test_index_verification.py:94-98、test_api_surface_no_5xx.py:240-253）。
    - `get_rag_pipeline` 是 `@lru_cache`：必须先安装 None LLM 构建器、再清缓存，
      丢弃同进程更早 API 测试缓存的真实 `AsyncOpenAI` 管线；测试结束（finally）
      再清一次。构造出的管线必须 `openai_client is None`，测试进程零外部 LLM 调用。
    - 文档锁命令通过真实 Redis 客户端记录（`_RecordingRedisClient`），断言锁确实
      由真实 Redis SETNX 获取并在成功后释放，排除"Redis 失败被吞掉后无锁降级"。
    """
    _require_integration()
    problems = await _pipeline_service_problems()
    if problems:
        pytest.skip("pipeline E2E 所需真实服务不可用：" + "；".join(problems))

    await _reset_pipeline_process_singletons()

    import app.dependencies as deps_mod
    from app.services.rag_service import rag_service

    monkeypatch.setattr(deps_mod, "_build_openai_client", lambda: None)
    monkeypatch.setattr(deps_mod, "_build_rerank_client", lambda: None)
    deps_mod.get_rag_pipeline.cache_clear()
    try:
        pipeline = deps_mod.get_rag_pipeline()
        assert pipeline.openai_client is None, "E2E 进程内不得存在真实 LLM 客户端"
        assert rag_service.openai_client is None, "RAG 门面不得暴露真实 LLM 客户端"
        assert deps_mod.get_rag_pipeline.cache_info().currsize == 1

        suffix = uuid.uuid4().hex[:12]
        bucket = f"docmind-e2e-pipeline-{suffix}"
        topic = f"docmind-e2e-pipeline-{suffix}"
        group_id = f"docmind-e2e-pipeline-{suffix}"
        marker = f"b35pipeline{suffix}"
        text_content = _pipeline_document_text(marker)
        payload = text_content.encode("utf-8")
        dimension = int(settings.VECTOR_DIMENSION)

        # 唯一替身：确定性本地向量；记录调用/文本/维度。任何外部 embedding 调用都会
        # 缺失记录并让断言变红。LLM 构建器已钉为 None（见上），摘要/图谱抽取无网络。
        embedding_calls: list[list[str]] = []
        embedding_dims: list[list[int]] = []

        async def fake_get_embeddings(texts):
            snapshot = [str(item) for item in texts]
            vectors = [_deterministic_vector(item, dimension) for item in snapshot]
            embedding_calls.append(snapshot)
            embedding_dims.append([len(vector) for vector in vectors])
            return vectors

        monkeypatch.setattr(embedding_service, "get_embeddings", fake_get_embeddings)
        # parser 通过 settings.MINIO_BUCKET_NAME 下载；指向唯一 bucket，测试结束随
        # cleanup 删除 bucket，不触碰共享 bucket 数据。
        monkeypatch.setattr(settings, "MINIO_BUCKET_NAME", bucket)

        raw = _fresh_raw_client()
        resources = _PipelineResources(
            maker=AsyncSessionLocal,
            raw_minio=raw,
            bucket=bucket,
            topic=topic,
            group_id=group_id,
            minio_bucket_checked_before=minio_client._bucket_checked,
        )
        raw.make_bucket(bucket)

        async def _body() -> None:
            seeded = await _seed_pipeline_rows(
                AsyncSessionLocal, suffix=suffix, content_size=len(payload)
            )
            resources.org_id = seeded.org_id
            resources.kb_id = seeded.kb_id
            resources.user_id = seeded.user_id
            resources.document_id = seeded.document_id
            resources.job_id = seeded.job_id
            resources.object_name = seeded.object_name

            minio_client.put_object(
                seeded.object_name,
                io.BytesIO(payload),
                len(payload),
                content_type="text/plain",
            )

            bootstrap = _kafka_bootstrap_servers()
            admin = AIOKafkaAdminClient(bootstrap_servers=bootstrap, request_timeout_ms=15_000)
            resources.admin = admin
            await asyncio.wait_for(admin.start(), timeout=_KAFKA_CALL_TIMEOUT_SECONDS)
            await asyncio.wait_for(
                admin.create_topics(
                    [NewTopic(name=topic, num_partitions=1, replication_factor=1)],
                    timeout_ms=15_000,
                ),
                timeout=_KAFKA_CALL_TIMEOUT_SECONDS,
            )

            producer = AIOKafkaProducer(
                bootstrap_servers=bootstrap,
                value_serializer=lambda value: json.dumps(value).encode("utf-8"),
            )
            resources.producer = producer
            await asyncio.wait_for(producer.start(), timeout=_KAFKA_CALL_TIMEOUT_SECONDS)

            consumer = AIOKafkaConsumer(
                topic,
                bootstrap_servers=bootstrap,
                group_id=group_id,
                value_deserializer=lambda raw_value: json.loads(raw_value.decode("utf-8")),
                auto_offset_reset="earliest",
                enable_auto_commit=False,
            )
            resources.consumer = consumer
            await asyncio.wait_for(consumer.start(), timeout=_KAFKA_CALL_TIMEOUT_SECONDS)
            await _wait_for_assignment(consumer, topic)

            resources.es_client = await get_elasticsearch()
            resources.redis_client = await get_redis()

            # M1：记录真实 Redis 上的锁命令。doc_processor 在调用点执行
            # `from app.core.redis import get_redis`，因此 patch 模块属性即可包住
            # 真实客户端（不是替身：所有命令都委托给真实连接）。
            from app.core import redis as redis_mod

            real_get_redis = redis_mod.get_redis
            redis_events: list[tuple[str, tuple, dict[str, Any], Any]] = []

            async def recording_get_redis():
                return _RecordingRedisClient(await real_get_redis(), redis_events)

            monkeypatch.setattr(redis_mod, "get_redis", recording_get_redis)

            beats: list[float] = []

            def on_touch() -> None:
                beats.append(asyncio.get_running_loop().time())

            # 真实 run_consume_loop + 默认回调（真实 processor.process，on_progress=beat）。
            resources.consume_task = asyncio.create_task(run_consume_loop(consumer, touch=on_touch))

            message = {
                "document_id": seeded.document_id,
                "organization_id": seeded.org_id,
                "job_id": seeded.job_id,
                "file_path": seeded.object_name,
                "filename": seeded.filename,
                "file_type": "txt",
                "action": "process",
                "parse_profile": "auto",
            }
            metadata = await asyncio.wait_for(
                producer.send_and_wait(topic, message), timeout=_KAFKA_CALL_TIMEOUT_SECONDS
            )

            await _wait_document_terminal(AsyncSessionLocal, seeded.document_id, seeded.job_id)
            await _wait_commit(consumer, topic, metadata.partition, int(metadata.offset) + 1)
            await _assert_pipeline_results(
                resources,
                marker=marker,
                dimension=dimension,
                embedding_calls=embedding_calls,
                embedding_dims=embedding_dims,
                beats=beats,
            )

            # M1：锁必须由真实 Redis 成功 SETNX 获取，并在处理后释放
            # （processor 在 Redis 不可用时会吞掉异常无锁处理——这里排除该降级）。
            lock_key = f"doc:{seeded.document_id}:processing"
            assert _lock_acquired_via_real_redis(redis_events, seeded.document_id), (
                "processor 必须通过真实 Redis 客户端成功 SETNX 获取文档锁（不得被吞掉降级）"
            )
            assert await resources.redis_client.exists(lock_key) == 0, "处理成功后文档锁必须释放"

        await _run_e2e_with_pipeline_cleanup(resources, _body)

        # ── 成功路径清理读回（全部有界；失败路径由 finally + 单测 spy 保证）──
        bucket_exists = await asyncio.wait_for(
            asyncio.to_thread(raw.bucket_exists, bucket),
            timeout=_CLEANUP_MINIO_TIMEOUT_SECONDS,
        )
        assert not bucket_exists, "清理后测试 bucket 应已删除"
        assert await _wait_minio_object_absent(raw, bucket, resources.object_name), (
            "清理后测试 MinIO 对象应不存在"
        )
        assert await _wait_db_rows_absent(
            AsyncSessionLocal,
            [
                (Document, resources.document_id),
                (KnowledgeProcessingJob, resources.job_id),
                (KnowledgeBase, resources.kb_id),
                (Organization, resources.org_id),
                (User, resources.user_id),
            ],
        ), "清理后测试 DB 行应全部删除"
        for key in (
            f"doc:{resources.document_id}:processing",
            f"rag:graph:{resources.org_id}",
            f"rag:graph:docs:{resources.org_id}",
        ):
            assert await _wait_redis_key_absent(resources.redis_client, key), (
                f"清理后 Redis 键应删除：{key}"
            )

        es_client = await get_elasticsearch()
        await asyncio.wait_for(
            es_client.indices.refresh(index=settings.ELASTICSEARCH_INDEX_NAME),
            timeout=_ES_CALL_TIMEOUT_SECONDS,
        )
        remaining = await asyncio.wait_for(
            es_client.count(
                index=settings.ELASTICSEARCH_INDEX_NAME,
                query={"term": {"document_id": resources.document_id}},
            ),
            timeout=_ES_CALL_TIMEOUT_SECONDS,
        )
        assert int(remaining.get("count", 0)) == 0, "清理后该文档的 ES chunk 应清零"

        group_absent = await _consumer_group_absent_best_effort(
            _kafka_bootstrap_servers(), group_id
        )
        group_problem = _consumer_group_absence_problem(group_absent)
        if group_problem is not None:
            pytest.fail(group_problem)
        elif group_absent is None:  # Windows 本地 Kafka 删除 topic 会退出（平台限制）
            logger.warning(
                "清理后 Kafka broker 不可达，跳过 consumer group 不存在断言（Linux CI 强制执行）"
            )
        else:
            assert group_absent, "清理后测试 consumer group 应不再列出"

        topic_absent = await _topic_absent_best_effort(_kafka_bootstrap_servers(), topic)
        problem = _topic_absence_problem(topic_absent)
        if problem is not None:
            pytest.fail(problem)
        elif topic_absent is None:  # Windows 本地 Kafka 删除 topic 会退出（平台限制）
            logger.warning("清理后 Kafka broker 不可达，跳过 topic 不存在断言（Linux CI 强制执行）")
        else:
            assert topic_absent, "清理后测试 topic 应已删除"
    finally:
        deps_mod.get_rag_pipeline.cache_clear()
        await _reset_pipeline_process_singletons()


# ── CI 哨兵：不经过 RUN_INTEGRATION 门，REQUIRE=1 时缺服务必须失败 ───


@pytest.mark.asyncio
async def test_pipeline_ci_services_not_silently_skipped():
    """哨兵独立于 RUN_INTEGRATION：CI 漏设 RUN_INTEGRATION 也必须显式失败。

    与批次三十三 MinIO/Kafka 哨兵互补：本哨兵额外要求 ES/Redis/MySQL（含
    pipeline 所需表），防止 worker 链路在 CI 上因缺服务整组静默 skip。
    """
    if os.getenv("REQUIRE_MINIO_KAFKA") != "1":
        pytest.skip("REQUIRE_MINIO_KAFKA 未设置（本地运行允许服务缺失时 skip）")

    problems = await _pipeline_service_problems()
    assert not problems, "REQUIRE_MINIO_KAFKA=1，但 pipeline E2E 所需真实服务不可用：" + "；".join(
        problems
    )

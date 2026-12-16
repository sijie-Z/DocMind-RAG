"""收口 worker 进程内绑定事件循环的全局异步资源。

``supervise()`` 会在同一个进程里反复以新的 ``asyncio.run(consume())`` 重投失败
文档；SQLAlchemy 连接池、Redis / Elasticsearch 客户端、OpenAI SDK 的 httpx
连接池以及进程级 asyncio 锁都在首次使用时绑定到当时的事件循环。若不在该循环
关闭前显式释放，下一次 ``asyncio.run`` 会复用已关闭循环上的连接：

- ``Event loop is closed``（Redis 锁读写 / SQLAlchemy 连接终止 / outbox 排空）；
- Redis 文档锁释放失败，留下 ``doc:{id}:processing`` 幻影锁（TTL 180s），
  整条 Kafka 分区在锁过期前被 DEFERRED 阻塞。

本模块提供 :func:`shutdown_loop_resources`，必须在事件循环仍然存活时调用
（``consume()`` 的 ``finally``）。每一项独立兜底，清理失败只告警、不掩盖原异常。
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)


async def _close_database() -> None:
    from app.core.database import close_db

    await close_db()


async def _close_redis() -> None:
    from app.core.redis import close_redis

    await close_redis()


async def _close_elasticsearch() -> None:
    from app.core.elasticsearch import close_elasticsearch

    await close_elasticsearch()


async def _close_embedding() -> None:
    from app.services.embedding_service import embedding_service

    await embedding_service.aclose()


async def _close_rag_clients() -> None:
    from app.dependencies import close_rag_clients

    await close_rag_clients()


async def _close_llm_failover() -> None:
    from app.core.llm_failfast import close_failover_clients

    await close_failover_clients()


# 异步资源按顺序收口：先释放最底层的连接池，再重建各服务持有者。
_ASYNC_CLOSERS = (
    ("database", _close_database),
    ("redis", _close_redis),
    ("elasticsearch", _close_elasticsearch),
    ("embedding", _close_embedding),
    ("rag_clients", _close_rag_clients),
    ("llm_failover", _close_llm_failover),
)


def _reset_quota_locks() -> None:
    """清空组织配额缓存与进程级 asyncio.Lock（旧锁绑定旧循环）。"""
    from app.services.organization_settings_service import reset_quota_caches

    reset_quota_caches()


def _reset_processor_locks() -> None:
    """清空文档处理锁的进程内活动登记（旧循环的心跳已随循环一起结束）。"""
    from app.worker.doc_processor import reset_process_lock_registry

    reset_process_lock_registry()


_SYNC_RESETS = (
    ("quota_locks", _reset_quota_locks),
    ("processor_locks", _reset_processor_locks),
)


async def shutdown_loop_resources() -> None:
    """在事件循环关闭前释放并重置所有绑定本循环的全局资源（幂等）。

    必须在当前事件循环仍可 ``await`` 时调用——不要在 ``asyncio.run`` 返回之后
    再清理（那时循环已关闭，关闭连接本身就会抛 ``Event loop is closed``）。
    """
    for name, closer in _ASYNC_CLOSERS:
        try:
            await closer()
        except Exception as e:  # noqa: BLE001 - 单个资源清理失败不得阻断其它清理
            logger.warning(
                "[CONSUMER] loop resource cleanup failed (%s): %s: %s",
                name,
                type(e).__name__,
                e,
            )
    for name, reset in _SYNC_RESETS:
        try:
            reset()
        except Exception as e:  # noqa: BLE001
            logger.warning(
                "[CONSUMER] loop resource reset failed (%s): %s: %s",
                name,
                type(e).__name__,
                e,
            )

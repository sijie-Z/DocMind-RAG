"""Dual-track document processing queue transport (ADR-009 D1 / Phase 2B-2).

Supports three modes via ``settings.QUEUE_TRANSPORT``:
- ``kafka`` (default): Enterprise primary channel using ``AIOKafkaProducer`` /
  ``AIOKafkaConsumer``. Never writes to Redis Streams on failure.
- ``redis_streams``: Lite single-node mode backed solely by bounded Redis Streams
  (``XADD MAXLEN ~``, ``XREADGROUP``, ``XAUTOCLAIM``, ``XACK``, bounded DLQ).
- ``auto``: Kafka primary with automatic fallback to Redis Streams when Kafka is
  uninitialized or publish fails; worker drains both cleanly.
"""

from __future__ import annotations

import json
import logging
import time
from abc import ABC, abstractmethod
from typing import Any, Literal

from app.core.config import settings
from app.core.log_safety import log_safe

logger = logging.getLogger(__name__)

QueueTransportMode = Literal["kafka", "redis_streams", "auto"]
VALID_QUEUE_TRANSPORTS: tuple[QueueTransportMode, ...] = ("kafka", "redis_streams", "auto")
_warned_invalid_transports: set[str] = set()


def resolve_queue_transport_mode(raw: str | None = None) -> QueueTransportMode:
    """Normalize and validate ``QUEUE_TRANSPORT``; invalid values warn once and fall back to ``kafka``."""
    candidate = settings.QUEUE_TRANSPORT if raw is None else raw
    normalized = str(candidate or "").strip().lower()
    if normalized in VALID_QUEUE_TRANSPORTS:
        return normalized  # type: ignore[return-value]
    if not normalized:
        return "kafka"
    if normalized not in _warned_invalid_transports:
        _warned_invalid_transports.add(normalized)
        logger.warning(
            "Unknown QUEUE_TRANSPORT=%r; falling back to 'kafka' (valid: %s)",
            log_safe(candidate),
            ", ".join(VALID_QUEUE_TRANSPORTS),
        )
    return "kafka"


def decode_stream_fields(fields: dict[Any, Any] | None) -> dict[str, str]:
    """Decode Redis Streams field mapping defensively whether client returns bytes or str."""
    decoded: dict[str, str] = {}
    for raw_k, raw_v in (fields or {}).items():
        key = raw_k.decode("utf-8", errors="replace") if isinstance(raw_k, bytes) else str(raw_k)
        val = raw_v.decode("utf-8", errors="replace") if isinstance(raw_v, bytes) else str(raw_v)
        decoded[key] = val
    return decoded


def _safe_log_summary(message: dict[str, Any]) -> str:
    """Format non-sensitive scalar metadata for logs (never logs file_path or raw payload)."""
    parts = []
    for key in ("document_id", "job_id", "organization_id", "action", "parse_profile"):
        val = message.get(key)
        if isinstance(val, (str, int)) and not isinstance(val, bool):
            parts.append(f"{key}={log_safe(val)}")
    return ", ".join(parts)[:200]


class DocumentQueueTransport(ABC):
    """Abstract queue transport for document parsing & indexing tasks."""

    name: str

    @abstractmethod
    async def start(self) -> None:
        """Start transport resources (idempotent)."""

    @abstractmethod
    async def stop(self) -> None:
        """Stop transport resources gracefully."""

    @abstractmethod
    async def publish(
        self,
        message: dict[str, Any],
        *,
        key: str | None = None,
        topic: str | None = None,
    ) -> bool:
        """Publish a task message. Returns True when broker accepted it."""

    @abstractmethod
    def describe_health(
        self,
        *,
        kafka_status: str | None = None,
        redis_status: str | None = None,
    ) -> dict[str, Any]:
        """Return non-blocking transport status metadata without probing network."""


class KafkaDocumentQueueTransport(DocumentQueueTransport):
    """Enterprise primary transport delegating to existing ``KafkaProducerClient``."""

    name = "kafka"

    def __init__(self, kafka_client: Any = None, *, topic: str | None = None) -> None:
        self._kafka_client = kafka_client
        self._topic = topic

    def _client(self) -> Any:
        if self._kafka_client is not None:
            return self._kafka_client
        from app.core.kafka_client import kafka_producer

        return kafka_producer

    async def start(self) -> None:
        await self._client().start()

    async def stop(self) -> None:
        await self._client().stop()

    async def publish(
        self,
        message: dict[str, Any],
        *,
        key: str | None = None,
        topic: str | None = None,
    ) -> bool:
        effective_topic = topic or self._topic or settings.KAFKA_FILE_PROCESSING_TOPIC
        client = self._client()
        if key is None:
            return bool(await client.send_message(effective_topic, message))
        return bool(await client.send_message(effective_topic, message, key=key))

    def describe_health(
        self,
        *,
        kafka_status: str | None = None,
        redis_status: str | None = None,
    ) -> dict[str, Any]:
        active = "kafka" if kafka_status == "healthy" else "local_fallback"
        return {
            "configured": "kafka",
            "active_backend": active,
            "fallback_enabled": False,
            "degraded": kafka_status != "healthy",
        }


class RedisStreamsDocumentQueueTransport(DocumentQueueTransport):
    """Lite / fallback transport backed by bounded Redis Streams consumer groups."""

    name = "redis_streams"

    def __init__(
        self,
        *,
        redis_client: Any = None,
        stream_key: str | None = None,
        group_name: str | None = None,
        dlq_stream: str | None = None,
        maxlen: int | None = None,
    ) -> None:
        self._redis_client = redis_client
        self.stream_key = stream_key or settings.DOCUMENT_QUEUE_REDIS_STREAM
        self.group_name = group_name or settings.DOCUMENT_QUEUE_REDIS_GROUP
        self.dlq_stream = dlq_stream or settings.DOCUMENT_QUEUE_REDIS_DLQ_STREAM
        self.maxlen = int(maxlen if maxlen is not None else settings.DOCUMENT_QUEUE_REDIS_MAXLEN)

    async def _client(self) -> Any:
        if self._redis_client is not None:
            return self._redis_client
        from app.core.redis import get_redis

        return await get_redis()

    async def start(self) -> None:
        client = await self._client()
        await self.ensure_group(client)

    async def stop(self) -> None:
        return None

    async def ensure_group(self, client: Any | None = None) -> None:
        """Create the Redis Streams consumer group idempotently (BUSYGROUP safe)."""
        redis = client if client is not None else await self._client()
        try:
            await redis.xgroup_create(self.stream_key, self.group_name, "0", mkstream=True)
        except Exception as exc:  # noqa: BLE001 - BUSYGROUP means group already exists
            if "BUSYGROUP" in str(exc):
                return
            raise

    async def publish(
        self,
        message: dict[str, Any],
        *,
        key: str | None = None,
        topic: str | None = None,
    ) -> bool:
        if not isinstance(message, dict):
            logger.warning("Refusing non-dict document queue payload: %s", type(message).__name__)
            return False
        try:
            payload = json.dumps(message, ensure_ascii=False)
            fields: dict[str, str] = {
                "payload": payload,
                "document_id": str(key if key is not None else message.get("document_id") or ""),
                "enqueued_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "transport": self.name,
            }
            if message.get("job_id") is not None:
                fields["job_id"] = str(message["job_id"])
            redis = await self._client()
            entry_id = await redis.xadd(
                self.stream_key,
                fields,
                maxlen=self.maxlen,
                approximate=True,
            )
            logger.info(
                "Enqueued document task to Redis Stream %s id=%s (%s)",
                self.stream_key,
                log_safe(entry_id),
                _safe_log_summary(message),
            )
            return True
        except Exception as exc:  # noqa: BLE001 - callers fall back to local_fallback instead of 500
            logger.warning(
                "Redis Streams document enqueue failed (%s): %s",
                self.stream_key,
                log_safe(exc),
            )
            return False

    async def push_dead_letter(
        self,
        client: Any,
        *,
        entry_id: str,
        payload_raw: str,
        document_id: str = "",
        job_id: int | str | None = None,
        attempts: int = 0,
        reason: str = "max_delivery_attempts",
    ) -> bool:
        """Append a bounded dead-letter record (best-effort; never blocks terminal ACK)."""
        try:
            fields: dict[str, str] = {
                "entry_id": str(entry_id),
                "document_id": str(document_id or ""),
                "attempts": str(attempts),
                "reason": str(reason)[:200],
                "failed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "payload": str(payload_raw or "")[:32_768],
            }
            if job_id is not None:
                fields["job_id"] = str(job_id)
            await client.xadd(
                self.dlq_stream,
                fields,
                maxlen=self.maxlen,
                approximate=True,
            )
            return True
        except Exception as exc:  # noqa: BLE001 - DLQ failure must not prevent terminal ACK
            logger.error(
                "[QUEUE_DLQ] failed to write dead-letter entry %s to %s: %s",
                log_safe(entry_id),
                self.dlq_stream,
                log_safe(exc),
            )
            return False

    def describe_health(
        self,
        *,
        kafka_status: str | None = None,
        redis_status: str | None = None,
    ) -> dict[str, Any]:
        active = "redis_streams" if redis_status == "healthy" else "local_fallback"
        return {
            "configured": "redis_streams",
            "active_backend": active,
            "fallback_enabled": False,
            "degraded": redis_status != "healthy",
        }


async def publish_document_task(
    message: dict[str, Any],
    *,
    kafka_client: Any = None,
    topic: str | None = None,
    redis_client: Any = None,
    mode: str | None = None,
) -> tuple[bool, str]:
    """Publish a document processing task according to ``QUEUE_TRANSPORT``.

    Returns ``(accepted, backend_name)`` where ``backend_name`` is one of
    ``"kafka"``, ``"redis_streams"``, or ``"none"`` (when ``auto`` exhausts both).
    Never raises on broker unavailability so HTTP callers preserve ``local_fallback``.
    """
    resolved = resolve_queue_transport_mode(mode)
    if resolved == "redis_streams":
        rs = RedisStreamsDocumentQueueTransport(redis_client=redis_client)
        ok = await rs.publish(message)
        return ok, "redis_streams"

    kafka = KafkaDocumentQueueTransport(kafka_client=kafka_client, topic=topic)
    try:
        sent = await kafka.publish(message, topic=topic)
    except Exception as exc:  # noqa: BLE001 - keep local_fallback / auto-degrade contract
        logger.warning("Kafka send failed (%s): %s", resolved, log_safe(exc))
        sent = False

    if sent:
        return True, "kafka"
    if resolved == "kafka":
        return False, "kafka"

    logger.warning("Kafka unavailable in auto mode; degrading document task to Redis Streams")
    rs = RedisStreamsDocumentQueueTransport(redis_client=redis_client)
    if await rs.publish(message):
        return True, "redis_streams"
    return False, "none"


def describe_queue_transport(
    *,
    kafka_status: str | None = None,
    redis_status: str | None = None,
    mode: str | None = None,
) -> dict[str, Any]:
    """Build non-blocking ``queue_transport`` health payload from already-collected statuses."""
    resolved = resolve_queue_transport_mode(mode)
    if resolved == "kafka":
        return KafkaDocumentQueueTransport().describe_health(
            kafka_status=kafka_status, redis_status=redis_status
        )
    if resolved == "redis_streams":
        return RedisStreamsDocumentQueueTransport().describe_health(
            kafka_status=kafka_status, redis_status=redis_status
        )
    if kafka_status == "healthy":
        return {
            "configured": "auto",
            "active_backend": "kafka",
            "fallback_enabled": True,
            "degraded": False,
        }
    if redis_status == "healthy":
        return {
            "configured": "auto",
            "active_backend": "redis_streams",
            "fallback_enabled": True,
            "degraded": True,
        }
    return {
        "configured": "auto",
        "active_backend": "local_fallback",
        "fallback_enabled": True,
        "degraded": True,
    }

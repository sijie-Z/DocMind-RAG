import json
import logging
from typing import Any

from aiokafka import AIOKafkaProducer

from app.core.config import settings

logger = logging.getLogger(__name__)


class KafkaProducerClient:
    def __init__(self):
        self.producer = None
        self.bootstrap_servers = settings.KAFKA_BOOTSTRAP_SERVERS

    async def start(self):
        try:
            self.producer = AIOKafkaProducer(
                bootstrap_servers=self.bootstrap_servers,
                value_serializer=lambda v: json.dumps(v).encode("utf-8"),
                # 批次五十二：按 document_id 做消息 key——同一文档的（重投/重建）
                # 消息固定落到同一 partition，与 partition 内顺序消费/提交位点
                # 共同保证幂等；Redis 锁不可用时也不会因跨分区并发而重复处理。
                key_serializer=lambda k: k if isinstance(k, bytes) else str(k).encode("utf-8"),
            )
            await self.producer.start()
            logger.info("Kafka producer started")
        except Exception as e:
            logger.error(f"Failed to start Kafka producer: {e}")
            # Do not raise, allow app to start without Kafka (but features will fail)
            self.producer = None

    async def stop(self):
        if self.producer:
            await self.producer.stop()
            logger.info("Kafka producer stopped")

    async def send_message(self, topic: str, value: Any, key: Any = None) -> bool:
        if not self.producer:
            logger.warning("Kafka producer is not initialized, skipping message send")
            return False

        if key is None and isinstance(value, dict):
            doc_id = value.get("document_id")
            if doc_id:
                key = str(doc_id)

        try:
            await self.producer.send_and_wait(topic, value, key=key)
            # 安全修复：日志不再记录完整消息内容（可能含文档路径等敏感信息），只记录键
            keys = ", ".join(f"{k}={v}" for k, v in value.items() if isinstance(v, (str, int)))[
                :200
            ]
            logger.info(f"Sent message to topic {topic} ({keys})")
            return True
        except Exception as e:
            logger.error(f"Error sending message to Kafka: {e}")
            raise


# Global instance
kafka_producer = KafkaProducerClient()

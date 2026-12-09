"""批次三十三：KafkaProducerClient 直接单测（fake producer，不连 broker）。"""

import pytest

import app.core.kafka_client as kc_module
from app.core.kafka_client import KafkaProducerClient


class _FakeProducer:
    def __init__(self, *, fail_send: bool = False) -> None:
        self.fail_send = fail_send
        self.started = False
        self.stopped = False
        self.sent: list[tuple[str, object]] = []

    async def start(self) -> None:
        self.started = True

    async def stop(self) -> None:
        self.stopped = True

    async def send_and_wait(self, topic: str, value: object, key: object = None) -> None:
        if self.fail_send:
            raise RuntimeError("broker rejected")
        self.sent.append((topic, value, key))


@pytest.mark.asyncio
async def test_send_message_without_producer_returns_false():
    client = KafkaProducerClient()
    client.producer = None

    assert await client.send_message("topic", {"a": 1}) is False


@pytest.mark.asyncio
async def test_send_message_calls_send_and_wait_once():
    fake = _FakeProducer()
    client = KafkaProducerClient()
    client.producer = fake

    assert await client.send_message("topic", {"a": 1}) is True
    assert fake.sent == [("topic", {"a": 1}, None)]


@pytest.mark.asyncio
async def test_send_message_keys_by_document_id():
    """批次五十二：同一文档的消息必须同 key → 同 partition（Redis 锁失效时也不并发重复处理）。"""
    fake = _FakeProducer()
    client = KafkaProducerClient()
    client.producer = fake

    await client.send_message("topic", {"document_id": "doc-1", "job_id": 1})
    await client.send_message("topic", {"document_id": "doc-1", "job_id": 2})
    await client.send_message("topic", {"job_id": 3})

    assert [sent[2] for sent in fake.sent] == ["doc-1", "doc-1", None]


@pytest.mark.asyncio
async def test_send_message_accepts_explicit_key():
    fake = _FakeProducer()
    client = KafkaProducerClient()
    client.producer = fake

    await client.send_message("topic", {"document_id": "doc-1"}, key="override")
    assert fake.sent == [("topic", {"document_id": "doc-1"}, "override")]


@pytest.mark.asyncio
async def test_send_message_propagates_broker_failure():
    client = KafkaProducerClient()
    client.producer = _FakeProducer(fail_send=True)

    with pytest.raises(RuntimeError):
        await client.send_message("topic", {"a": 1})


@pytest.mark.asyncio
async def test_start_builds_and_starts_producer(monkeypatch):
    fake = _FakeProducer()
    captured: dict = {}

    def _factory(**kwargs):
        captured.update(kwargs)
        return fake

    monkeypatch.setattr(kc_module, "AIOKafkaProducer", _factory)
    client = KafkaProducerClient()

    await client.start()

    assert client.producer is fake
    assert fake.started is True
    assert callable(captured.get("key_serializer")), "producer 必须配置 key_serializer"
    assert captured["key_serializer"]("doc-1") == b"doc-1"


@pytest.mark.asyncio
async def test_start_failure_is_non_fatal_and_leaves_producer_none(monkeypatch):
    class _BrokenProducer:
        async def start(self) -> None:
            raise RuntimeError("no broker")

    monkeypatch.setattr(kc_module, "AIOKafkaProducer", lambda **kwargs: _BrokenProducer())
    client = KafkaProducerClient()

    await client.start()  # 不抛：应用允许 Kafka 不可用时启动

    assert client.producer is None


@pytest.mark.asyncio
async def test_stop_stops_producer_and_is_noop_without_one():
    client = KafkaProducerClient()
    await client.stop()  # producer 为 None：no-op

    fake = _FakeProducer()
    client.producer = fake
    await client.stop()
    assert fake.stopped is True

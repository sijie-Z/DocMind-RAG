"""批次五十二：Kafka 消费分区级并行 / 同分区保序 / 重复投递幂等。

契约：
- 不同 partition 可并发处理（``DOC_PROCESSING_CONCURRENCY``），同 partition
  仍严格顺序处理并按条提交；
- 失败/延迟重投的位点语义不变（不提交、回卷、停驻）；
- 同一文档的重复消息由 processor 的 STALE_RUN / 锁语义幂等跳过，不重复索引。
"""

import asyncio
from types import SimpleNamespace

import pytest
from aiokafka.structs import TopicPartition

import app.worker.consumer as consumer_mod
from app.worker.consumer import run_consume_loop


class _Stop(Exception):
    """哨兵异常：假 consumer 脚本耗尽后抛出，用于结束死循环。"""


class _FakeConsumer:
    def __init__(self, batches):
        self._batches = list(batches)
        self.commits: list[dict] = []
        self.seeks: list[tuple[TopicPartition, int]] = []

    async def getmany(self, timeout_ms=0):
        if not self._batches:
            raise _Stop
        return self._batches.pop(0)

    async def commit(self, offsets=None):
        self.commits.append(offsets or {})

    def seek(self, tp, offset):
        self.seeks.append((tp, offset))


def _msg(value, offset, partition=0):
    return SimpleNamespace(value=value, topic="topic-0", partition=partition, offset=offset)


def _committed(consumer: _FakeConsumer) -> dict[tuple[str, int], int]:
    out: dict[tuple[str, int], int] = {}
    for commit in consumer.commits:
        for tp, meta in commit.items():
            out[(tp.topic, tp.partition)] = meta.offset
    return out


@pytest.mark.asyncio
async def test_partitions_are_processed_concurrently(monkeypatch):
    monkeypatch.setattr(consumer_mod, "DEFER_RETRY_DELAY_SECONDS", 0)
    started: list[str] = []
    both_started = asyncio.Event()
    active = 0
    max_active = 0

    async def fake_process(document_id, job_id):
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        started.append(document_id)
        try:
            if len(started) >= 2:
                both_started.set()
            # 串行实现下第一条会超时；consumer 会把超时吞成 False，因此必须用
            # record_attempt 硬失败兜底，不能让它伪装成成功提交。
            await asyncio.wait_for(both_started.wait(), timeout=1.0)
            return True
        finally:
            active -= 1

    async def forbidden_record(_job_id):  # pragma: no cover - 不得走到失败路径
        raise AssertionError("concurrency test must not take the failure path")

    tp0 = TopicPartition("topic-0", 0)
    tp1 = TopicPartition("topic-0", 1)
    consumer = _FakeConsumer(
        [
            {
                tp0: [_msg({"document_id": "doc-a"}, offset=0)],
                tp1: [_msg({"document_id": "doc-b"}, offset=0, partition=1)],
            }
        ]
    )

    with pytest.raises(_Stop):
        await run_consume_loop(
            consumer,
            process=fake_process,
            touch=lambda: None,
            record_attempt=forbidden_record,
            concurrency=2,
        )

    assert sorted(started) == ["doc-a", "doc-b"]
    assert max_active == 2, "两个分区必须真的同时在途（串行实现下 max_active=1）"
    assert _committed(consumer) == {("topic-0", 0): 1, ("topic-0", 1): 1}


@pytest.mark.asyncio
async def test_concurrency_one_serializes_partitions(monkeypatch):
    monkeypatch.setattr(consumer_mod, "DEFER_RETRY_DELAY_SECONDS", 0)
    order: list[str] = []
    active = 0
    max_active = 0

    async def fake_process(document_id, job_id):
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        try:
            await asyncio.sleep(0.02)
            order.append(document_id)
        finally:
            active -= 1
        return True

    consumer = _FakeConsumer(
        [
            {
                TopicPartition("topic-0", 0): [_msg({"document_id": "doc-a"}, 0)],
                TopicPartition("topic-0", 1): [_msg({"document_id": "doc-b"}, 0, partition=1)],
            }
        ]
    )

    with pytest.raises(_Stop):
        await run_consume_loop(consumer, process=fake_process, touch=lambda: None, concurrency=1)

    assert max_active == 1, "concurrency=1 时不得有第二个文档同时在途"
    assert order == ["doc-a", "doc-b"]


@pytest.mark.asyncio
async def test_same_partition_order_preserved_across_messages(monkeypatch):
    monkeypatch.setattr(consumer_mod, "DEFER_RETRY_DELAY_SECONDS", 0)
    order: list[str] = []
    active = 0
    max_active = 0

    async def fake_process(document_id, job_id):
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        try:
            await asyncio.sleep(0.005)
            order.append(document_id)
        finally:
            active -= 1
        return True

    consumer = _FakeConsumer(
        [
            {
                TopicPartition("topic-0", 0): [
                    _msg({"document_id": "doc-1"}, 0),
                    _msg({"document_id": "doc-2"}, 1),
                    _msg({"document_id": "doc-3"}, 2),
                ]
            }
        ]
    )

    with pytest.raises(_Stop):
        await run_consume_loop(consumer, process=fake_process, touch=lambda: None, concurrency=4)

    assert max_active == 1, "同一 partition 内必须顺序处理"
    assert order == ["doc-1", "doc-2", "doc-3"]
    assert _committed(consumer) == {("topic-0", 0): 3}


@pytest.mark.asyncio
async def test_duplicate_message_for_held_document_defers_without_commit(monkeypatch):
    """同一文档重复消息：持锁者未完成时第二条 DEFERRED → 不提交、回卷重投。"""
    monkeypatch.setattr(consumer_mod, "DEFER_RETRY_DELAY_SECONDS", 0)
    from app.worker.doc_processor import DEFERRED

    outcomes = iter([True, DEFERRED])
    calls: list[str] = []

    async def fake_process(document_id, job_id):
        calls.append(document_id)
        return next(outcomes)

    consumer = _FakeConsumer(
        [
            {
                TopicPartition("topic-0", 0): [
                    _msg({"document_id": "doc-dup", "job_id": 7}, 10),
                    _msg({"document_id": "doc-dup", "job_id": 7}, 11),
                ]
            }
        ]
    )

    with pytest.raises(_Stop):
        await run_consume_loop(consumer, process=fake_process, touch=lambda: None, concurrency=2)

    assert calls == ["doc-dup", "doc-dup"]
    assert _committed(consumer) == {("topic-0", 0): 11}, "只提交第一条（offset 10+1）"
    assert consumer.seeks == [(TopicPartition("topic-0", 0), 11)]


@pytest.mark.asyncio
async def test_completed_duplicate_message_is_skipped_by_stale_run(monkeypatch):
    """成功提交前崩溃后的重投：processor 判定 STALE_RUN 并返回 True。

    这里用 ``_load_and_mark_parsing`` 的真实分支验证：job SUCCESS 时直接返回
    STALE_RUN 且**不改写**文档的 INDEXED 终态（重复消息不重复索引）。
    """
    from app.models.document import DocumentStatus
    from app.models.knowledge_job import KnowledgeJobStatus
    from app.worker.doc_processor import STALE_RUN, DocumentProcessor

    class _Result:
        def __init__(self, value):
            self._value = value

        def scalar_one_or_none(self):
            return self._value

    class _Session:
        def __init__(self, doc, job, latest_job_id):
            self.doc = doc
            self.job = job
            self.latest_job_id = latest_job_id
            self.commits = 1

        async def execute(self, _statement):
            if self.commits == 1:
                self.commits += 1
                return _Result(self.doc)
            return _Result(self.latest_job_id)

        async def get(self, _model, _job_id):
            return self.job

    doc = SimpleNamespace(id="doc-1", status=DocumentStatus.INDEXED)
    job = SimpleNamespace(
        id=7,
        status=KnowledgeJobStatus.SUCCESS,
        trigger_type="upload",
    )
    session = _Session(doc, job, latest_job_id=7)

    class _Ctx:
        async def __aenter__(self):
            return session

        async def __aexit__(self, *args):
            return False

    monkeypatch.setattr("app.worker.doc_processor.AsyncSessionLocal", lambda: _Ctx())

    outcome = await DocumentProcessor()._load_and_mark_parsing("doc-1", 7)

    assert outcome is STALE_RUN
    assert doc.status == DocumentStatus.INDEXED, "陈旧重投不得把 INDEXED 打回 PARSING"

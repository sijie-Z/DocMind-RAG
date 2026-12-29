"""Unit tests for the worker consume loop: polling, commits, heartbeat (issue #156);
failure offset semantics (issue #301 批 D / #30, 评审 B1 修订).

用假 consumer 注入轮询脚本与异常，不依赖真实 Kafka，也不使用真实 sleep；
用手动 touch 记录器验证"每次轮询刷新心跳"，而不是在测试里等时间流逝。

#30 位点语义（复现原文：`_orchestrate/round2/_docs301/repro_30_baseline.txt`；
评审 B1 归档：`_orchestrate/round2/_rv316_docs301/`）：

- 文档级失败（``process`` 返回 False 或抛异常）**不得**提交该条偏移（修前 False
  被忽略、照样 commit）；
- 成功消息一律**按条显式提交** ``{tp: msg.offset + 1}``，绝不用无参 ``commit()``
  ——aIoKafka 的 ``getmany`` 返回批次时位点已推进到批尾+1，无参 commit 会把同批
  未处理/失败消息一并划过（批内 k≥1 失败不重投 + 批尾静默丢弃，评审 B1）；
- 重试预算未尽 → 抛 ``RedeliveryHalt`` 停住，重启从"最后一条成功"的下一格重投
  （失败消息与批尾全保）；预算耗尽（``job.retry_count`` 达上限或没有账本）→
  按条终局提交（死信语义）。

本文件的假 consumer（``PositionFakeConsumer``）**忠实建模位点推进语义**（评审 S2
同法）——旧的"只计数"替身无法发现 B1 洞，不再使用。
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.worker.consumer import (
    MAX_DELIVERY_ATTEMPTS,
    RedeliveryHalt,
    _record_failed_attempt,
    run_consume_loop,
)


class _Stop(Exception):
    """哨兵异常：假 consumer 脚本耗尽后抛出，用于结束死循环。"""


class PositionFakeConsumer:
    """忠实建模 aIoKafka 0.13 位点语义的替身（评审 B1/S2）：

    - ``getmany`` **返回批次时** position 推进到批尾+1
      （``consumer/fetcher.py`` 的 ``_update_position``）；
    - 无参 ``commit()`` 提交当前 position（会把已 yield 未处理的整批划过——
      修前缺陷的机制面；此替身下面无参提交立刻体现在 ``commits`` 的 None 与
      ``committed`` 跳到批尾上）；
    - 显式 ``commit({tp: OffsetAndMetadata})`` 只提交给定位点。
    """

    def __init__(self, batches, topic="topic-0", partition=0, start_offset=0):
        self._batches = list(batches)
        self._topic = topic
        self._partition = partition
        self.position = start_offset
        self.committed: dict[tuple[str, int], int] = {}
        self.commits: list = []  # 每次 commit 的实参（None 表示无参提交）

    async def getmany(self, timeout_ms=0):
        if not self._batches:
            raise _Stop
        item = self._batches.pop(0)
        if isinstance(item, BaseException):
            raise item
        for records in item.values():
            for m in records:
                if getattr(m, "offset", None) is not None:
                    self.position = m.offset + 1  # 返回即推进（fetcher 语义）
        return item

    async def commit(self, offsets=None):
        self.commits.append(offsets)
        if offsets is None:
            # 无参：提交当前 position（含已 yield 但未处理的消息）
            self.committed[(self._topic, self._partition)] = self.position
        else:
            for tp, om in offsets.items():
                self.committed[(tp.topic, tp.partition)] = om.offset


def _msg(value, offset):
    return SimpleNamespace(value=value, topic="topic-0", partition=0, offset=offset)


def _all_explicit(consumer) -> bool:
    """所有提交都是按条显式提交（无 None）。"""
    return bool(consumer.commits) and all(c is not None for c in consumer.commits)


@pytest.mark.asyncio
async def test_heartbeat_refreshed_on_every_poll_including_idle():
    # 三次空轮询（模拟空闲等待消息）→ 心跳应被刷新三次
    consumer = PositionFakeConsumer([{}, {}, {}])
    beats = []

    with pytest.raises(_Stop):
        await run_consume_loop(consumer, touch=lambda: beats.append("beat"))

    assert beats == ["beat", "beat", "beat"]


@pytest.mark.asyncio
async def test_message_processed_then_committed_explicitly_with_job_id():
    events = []

    async def fake_process(document_id, job_id):
        events.append(("process", document_id, job_id))

    consumer = PositionFakeConsumer(
        [{"topic-0": [_msg({"document_id": "doc-1", "job_id": 7}, offset=5)]}]
    )

    with pytest.raises(_Stop):
        await run_consume_loop(consumer, process=fake_process, touch=lambda: None)

    # 先处理、后提交；提交必须按条显式（{tp: offset+1}），不是无参提交
    assert events == [("process", "doc-1", 7)]
    assert _all_explicit(consumer)
    assert consumer.committed == {("topic-0", 0): 6}


@pytest.mark.asyncio
async def test_default_callback_receives_profile_as_keyword_not_on_progress(monkeypatch):
    """不注入 process：默认回调必须把档位作为关键字传给 processor.process，
    且 on_progress 保持可调用对象（位置传参曾让心跳回调变成字符串并 TypeError）。"""
    import app.worker.consumer as consumer_mod

    captured = {}

    class FakeProcessor:
        async def process(self, document_id, job_id, on_progress=None, parse_profile=None):
            captured.update(
                document_id=document_id,
                job_id=job_id,
                on_progress=on_progress,
                parse_profile=parse_profile,
            )
            return True

    monkeypatch.setattr(consumer_mod, "processor", FakeProcessor())

    consumer = PositionFakeConsumer(
        [
            {
                "topic-0": [
                    _msg(
                        {
                            "document_id": "doc-1",
                            "job_id": 7,
                            "parse_profile": "ocr",
                        },
                        offset=5,
                    )
                ]
            }
        ]
    )

    with pytest.raises(_Stop):
        await run_consume_loop(consumer, touch=lambda: None)

    assert captured["document_id"] == "doc-1"
    assert captured["job_id"] == 7
    assert captured["parse_profile"] == "ocr"
    assert callable(captured["on_progress"])
    assert consumer.committed == {("topic-0", 0): 6}


@pytest.mark.asyncio
async def test_parse_profile_from_message_forwarded_to_process():
    """消息带 parse_profile 时转发给 processor；旧两参回调不受影响。"""
    events = []

    async def fake_process(document_id, job_id, parse_profile=None):
        events.append((document_id, job_id, parse_profile))

    consumer = PositionFakeConsumer(
        [
            {
                "topic-0": [
                    _msg(
                        {
                            "document_id": "doc-1",
                            "job_id": 7,
                            "parse_profile": "ocr",
                        },
                        offset=5,
                    )
                ]
            }
        ]
    )

    with pytest.raises(_Stop):
        await run_consume_loop(consumer, process=fake_process, touch=lambda: None)

    assert events == [("doc-1", 7, "ocr")]


@pytest.mark.asyncio
async def test_non_dict_message_skipped_and_committed():
    processed = []

    async def fake_process(document_id, job_id):
        processed.append(document_id)

    consumer = PositionFakeConsumer([{"topic-0": [_msg(["not", "a", "dict"], offset=5)]}])

    with pytest.raises(_Stop):
        await run_consume_loop(consumer, process=fake_process, touch=lambda: None)

    assert processed == []
    assert _all_explicit(consumer)
    assert consumer.committed == {("topic-0", 0): 6}


@pytest.mark.asyncio
async def test_missing_document_id_committed_without_processing():
    processed = []

    async def fake_process(document_id, job_id):
        processed.append(document_id)

    consumer = PositionFakeConsumer([{"topic-0": [_msg({"job_id": 1}, offset=5)]}])

    with pytest.raises(_Stop):
        await run_consume_loop(consumer, process=fake_process, touch=lambda: None)

    assert processed == []
    assert _all_explicit(consumer)
    assert consumer.committed == {("topic-0", 0): 6}


@pytest.mark.asyncio
async def test_processing_error_at_batch_head_not_committed_and_halts():
    """#30 批首失败（k=0，既有用例保持）：抛异常 = 文档级失败 → 不提交、停住。

    本批 [o10 失败, o11 未处理]：整批未提交（committed 为空），重启从 o10 重投。
    变异点：把失败分支改回「log 后继续循环」（或无条件提交）→ 本用例红。
    """
    events = []

    async def fake_process(document_id, job_id):
        if document_id == "doc-1":
            raise RuntimeError("boom")
        events.append(("processed", document_id))

    consumer = PositionFakeConsumer(
        [
            {
                "topic-0": [
                    _msg({"document_id": "doc-1"}, offset=10),
                    _msg({"document_id": "doc-2"}, offset=11),
                ]
            }
        ]
    )
    recorded = []

    async def fake_record(job_id):
        recorded.append(job_id)
        return 1  # 预算未尽

    with pytest.raises(RedeliveryHalt) as ei:
        await run_consume_loop(
            consumer,
            process=fake_process,
            touch=lambda: events.append("beat"),
            record_attempt=fake_record,
        )

    # doc-1 失败：记账一次、零提交、后续消息未被处理（重启后整批重投）
    assert recorded == [None]
    assert events == ["beat"]
    assert consumer.commits == [], "失败批首不得有任何提交"
    assert consumer.committed == {}
    assert "no offset committed in this process run" in str(ei.value)


@pytest.mark.asyncio
async def test_failed_processing_false_at_batch_head_halts_when_budget_remains():
    """#30 核心用例：process 返回 False（修前被忽略照样 commit）→ 不提交 + 停住。

    复现对比（repro_30_baseline.txt）：修前注入 False → consumer.commits == 1。

    变异点：`if processed is False` 判断去掉（恢复"不看返回值直接 commit"）→ 红。
    """
    calls = []

    async def fake_process(document_id, job_id):
        calls.append((document_id, job_id))
        return False  # 文档级失败：doc/job 已在 processor 内落 FAILED

    consumer = PositionFakeConsumer(
        [{"topic-0": [_msg({"document_id": "doc-bad", "job_id": 7}, offset=7)]}]
    )

    async def fake_record(job_id):
        return 1  # 预算未尽

    with pytest.raises(RedeliveryHalt) as ei:
        await run_consume_loop(
            consumer,
            process=fake_process,
            touch=lambda: None,
            record_attempt=fake_record,
        )

    assert calls == [("doc-bad", 7)]
    assert consumer.commits == []
    assert "doc-bad" in str(ei.value)
    assert "no offset committed in this process run" in str(ei.value)


@pytest.mark.asyncio
async def test_failed_processing_terminal_commit_after_budget_exhausted():
    """#30：重试预算耗尽 → 按条终局提交（死信语义），循环继续处理后续消息。"""
    events = []

    async def fake_process(document_id, job_id):
        if document_id == "doc-bad":
            return False
        events.append(("processed", document_id))
        return True

    consumer = PositionFakeConsumer(
        [
            {
                "topic-0": [
                    _msg({"document_id": "doc-bad", "job_id": 7}, offset=7),
                    _msg({"document_id": "doc-ok", "job_id": 8}, offset=8),
                ]
            }
        ]
    )

    async def fake_record(job_id):
        return MAX_DELIVERY_ATTEMPTS  # 已耗尽

    with pytest.raises(_Stop):
        await run_consume_loop(
            consumer,
            process=fake_process,
            touch=lambda: None,
            record_attempt=fake_record,
        )

    # 毒消息终局提交后循环继续：doc-ok 处理并提交；两次都是按条显式提交
    assert events == [("processed", "doc-ok")]
    assert _all_explicit(consumer)
    assert consumer.commits and len(consumer.commits) == 2
    assert consumer.committed == {("topic-0", 0): 9}


@pytest.mark.asyncio
async def test_multi_message_batch_failure_redelivers_failed_and_tail():
    """[o100 成功 → o101 失败 → o102 未处理]：按条提交 → committed 停在 100+1；
    o101 重投、o102 不丢（评审 B1 要求的多消息用例）。

    修前（无参 commit）：o100 的提交把 getmany 已推进到的 position（103）一并
    提交——o101 永不重投、o102 被静默丢弃（doc 卡 PENDING/job 卡 QUEUED），
    而 halt 文本还声称"未提交"。

    变异点：commit 改回无参 → committed 变成 103、重启重投集为空 → 本用例红。
    """
    calls = []

    async def fake_process(document_id, job_id):
        calls.append(document_id)
        return document_id != "doc-101"

    async def fake_record(job_id):
        return 1  # 预算未尽

    records = [
        _msg({"document_id": "doc-100", "job_id": 100}, offset=100),
        _msg({"document_id": "doc-101", "job_id": 101}, offset=101),
        _msg({"document_id": "doc-102", "job_id": 102}, offset=102),
    ]
    consumer = PositionFakeConsumer([{"topic-0": records}], start_offset=100)

    with pytest.raises(RedeliveryHalt) as ei:
        await run_consume_loop(
            consumer,
            process=fake_process,
            touch=lambda: None,
            record_attempt=fake_record,
        )

    # 失败即停：o102 不得在本轮被处理；提交只到"最后一条成功"的下一格
    assert calls == ["doc-100", "doc-101"], "失败即停：批尾 o102 不得在本轮处理"
    assert _all_explicit(consumer)
    assert consumer.committed == {("topic-0", 0): 101}, (
        "必须只提交到最后成功点 100+1（修前无参提交会到 103）"
    )
    assert "last committed offset = 100" in str(ei.value), (
        "halt 文本必须与事实对齐（修前谎报 offset NOT committed）"
    )

    # 重启模拟：Kafka 从已提交位点重投 —— 重投集必须 = 批内未提交的全部
    resume_from = consumer.committed[("topic-0", 0)]
    redelivered = [m for m in records if m.offset >= resume_from]
    assert [m.value["document_id"] for m in redelivered] == ["doc-101", "doc-102"], (
        "o101 必须重投、o102 不得被静默丢弃"
    )

    resumed_calls = []

    async def ok_process(document_id, job_id):
        resumed_calls.append(document_id)
        return True

    restarted = PositionFakeConsumer([{"topic-0": redelivered}], start_offset=resume_from)
    with pytest.raises(_Stop):
        await run_consume_loop(restarted, process=ok_process, touch=lambda: None)

    assert resumed_calls == ["doc-101", "doc-102"], "重启后两条都须被重新投递并处理"
    assert restarted.committed == {("topic-0", 0): 103}


@pytest.mark.asyncio
async def test_success_returns_commit_explicitly():
    """回归对照：正常 True 返回按条显式提交（不触发任何失败路径）。"""
    consumer = PositionFakeConsumer([{"topic-0": [_msg({"document_id": "doc-1"}, offset=5)]}])

    async def fake_process(document_id, job_id):
        return True

    with pytest.raises(_Stop):
        await run_consume_loop(consumer, process=fake_process, touch=lambda: None)

    assert _all_explicit(consumer)
    assert consumer.committed == {("topic-0", 0): 6}


class TestRecordFailedAttempt:
    """_record_failed_attempt 的记账/边界语义（默认实现，注入假会话）。"""

    @pytest.mark.asyncio
    async def test_missing_job_id_returns_max_terminal(self):
        assert await _record_failed_attempt(None) == MAX_DELIVERY_ATTEMPTS

    @pytest.mark.asyncio
    async def test_missing_job_row_returns_max_terminal(self, monkeypatch):
        import app.core.database as db_mod

        session = SimpleNamespace(get=None)

        class _Ctx:
            async def __aenter__(self):
                return session

            async def __aexit__(self, *a):
                return False

        async def _get(model, job_id):
            return None

        session.get = _get
        monkeypatch.setattr(db_mod, "AsyncSessionLocal", lambda: _Ctx())
        assert await _record_failed_attempt(7) == MAX_DELIVERY_ATTEMPTS

    @pytest.mark.asyncio
    async def test_bump_increments_and_returns(self, monkeypatch):
        import app.core.database as db_mod

        job = SimpleNamespace(retry_count=1)
        commits = []

        class _Session:
            async def get(self, model, job_id):
                return job

            async def commit(self):
                commits.append(True)

        class _Ctx:
            async def __aenter__(self):
                return _Session()

            async def __aexit__(self, *a):
                return False

        monkeypatch.setattr(db_mod, "AsyncSessionLocal", lambda: _Ctx())
        assert await _record_failed_attempt(7) == 2
        assert job.retry_count == 2 and commits

    @pytest.mark.asyncio
    async def test_db_failure_treated_as_retryable(self, monkeypatch):
        import app.core.database as db_mod

        class _Ctx:
            async def __aenter__(self):
                raise RuntimeError("db down")

            async def __aexit__(self, *a):
                return False

        monkeypatch.setattr(db_mod, "AsyncSessionLocal", lambda: _Ctx())
        assert await _record_failed_attempt(7) == 0  # 保守按可重投（重启后自愈）


@pytest.mark.asyncio
async def test_poll_failure_propagates_to_caller():
    # 轮询异常（如 Kafka 断连）沿旧语义向上抛给 consume()，由容器重启兜底
    consumer = PositionFakeConsumer([RuntimeError("kafka down")])

    with pytest.raises(RuntimeError, match="kafka down"):
        await run_consume_loop(consumer, touch=lambda: None)

    assert consumer.commits == []


def _sid(entry_id: str | bytes) -> tuple[int, int]:
    text = entry_id.decode("utf-8", errors="replace") if isinstance(entry_id, bytes) else entry_id
    ms, _, seq = str(text).partition("-")
    return (int(ms), int(seq or "0"))


class _FakeRedisStreams:
    """In-memory async Redis Streams stub aligned with redis-py 8.2.1 signatures."""

    def __init__(
        self,
        *,
        initial_entries: list[tuple[str | bytes, dict]] | None = None,
        pending_entries: list[tuple[str | bytes, dict, str, int]] | None = None,
        scripted_new_batches: list[list[tuple[str | bytes, dict]]] | None = None,
        fail_dlq: bool = False,
        disable_xautoclaim: bool = False,
        xautoclaim_errors: list[Exception] | None = None,
        stop_after_empty: int = 1,
        on_empty_read=None,
    ):
        self.stream_entries: list[tuple[str | bytes, dict]] = list(initial_entries or [])
        self.scripted_new_batches = (
            list(scripted_new_batches) if scripted_new_batches is not None else None
        )
        self.new_cursor = 0
        # str(entry_id) -> (raw_id, fields, owner, idle_ms)
        self.pel: dict[str, tuple[str | bytes, dict, str, int]] = {}
        for eid, fields, owner, idle in pending_entries or []:
            key = eid.decode("utf-8") if isinstance(eid, bytes) else str(eid)
            self.pel[key] = (eid, dict(fields), owner, idle)
        self.acks: list[str] = []
        self.dlq: list[tuple[str, dict, int | None, bool]] = []
        self.groups_created: list[tuple[str, str, str, bool]] = []
        self.xread_calls: list[tuple[str, str]] = []
        self.xautoclaim_calls: list[tuple[str, int, str, int | None]] = []
        self.block_calls: list[int | None] = []
        self.fail_dlq = fail_dlq
        self.disable_xautoclaim = disable_xautoclaim
        self.xautoclaim_errors = list(xautoclaim_errors or [])
        self.stop_after_empty = stop_after_empty
        self.empty_reads = 0
        self.on_empty_read = on_empty_read

    async def xgroup_create(self, name, groupname, id="$", mkstream=False):
        self.groups_created.append((name, groupname, id, mkstream))
        return True

    async def xreadgroup(self, groupname, consumername, streams, count=None, block=None):
        name, cursor = next(iter(streams.items()))
        self.xread_calls.append((name, cursor))
        self.block_calls.append(block)
        limit = count if count is not None else 100
        if cursor != ">":
            c_tuple = _sid(cursor)
            owned = [
                (raw_id, dict(fields))
                for key, (raw_id, fields, owner, _idle) in sorted(
                    self.pel.items(), key=lambda kv: _sid(kv[0])
                )
                if owner == consumername and _sid(key) > c_tuple
            ]
            if not owned:
                return []
            return [[name, owned[:limit]]]

        if self.scripted_new_batches is not None:
            if not self.scripted_new_batches:
                raise _Stop
            batch = self.scripted_new_batches.pop(0)
            if batch:
                for eid, fields in batch:
                    key = eid.decode("utf-8") if isinstance(eid, bytes) else str(eid)
                    self.pel[key] = (eid, dict(fields), consumername, 0)
                return [[name, batch]]
        else:
            batch = self.stream_entries[self.new_cursor : self.new_cursor + limit]
            if batch:
                self.new_cursor += len(batch)
                for eid, fields in batch:
                    key = eid.decode("utf-8") if isinstance(eid, bytes) else str(eid)
                    self.pel[key] = (eid, dict(fields), consumername, 0)
                return [[name, batch]]

        self.empty_reads += 1
        if self.on_empty_read is not None:
            self.on_empty_read(self.empty_reads)
        if self.empty_reads > self.stop_after_empty:
            raise _Stop
        return []

    async def xautoclaim(
        self, name, groupname, consumername, min_idle_time, start_id="0-0", count=None
    ):
        self.xautoclaim_calls.append((name, min_idle_time, start_id, count))
        if self.disable_xautoclaim:
            raise RuntimeError("unknown command 'XAUTOCLAIM'")
        if self.xautoclaim_errors:
            raise self.xautoclaim_errors.pop(0)
        limit = count if count is not None else 100
        start_tuple = _sid(start_id)
        ordered = sorted(
            (item for item in self.pel.items() if _sid(item[0]) >= start_tuple),
            key=lambda kv: _sid(kv[0]),
        )
        claimed = []
        next_cursor = "0-0"
        for scanned, (key, (raw_id, fields, _owner, idle_ms)) in enumerate(ordered, start=1):
            if idle_ms >= min_idle_time:
                self.pel[key] = (raw_id, fields, consumername, 0)
                claimed.append((raw_id, dict(fields)))
            if scanned >= limit:
                if scanned < len(ordered):
                    next_cursor = ordered[scanned][0]
                break
        return [next_cursor, claimed, []]

    async def xack(self, name, groupname, *ids):
        for eid in ids:
            key = eid.decode("utf-8") if isinstance(eid, bytes) else str(eid)
            self.acks.append(key)
            self.pel.pop(key, None)
        return len(ids)

    async def xadd(self, name, fields, *, maxlen=None, approximate=True):
        if self.fail_dlq:
            raise RuntimeError("dlq write failed")
        entry_id = f"dlq-{len(self.dlq) + 1}-0"
        self.dlq.append((name, dict(fields), maxlen, approximate))
        return entry_id


def _stream_entry(entry_id: str, payload: dict) -> tuple[str, dict[str, str]]:
    import json

    return entry_id, {"payload": json.dumps(payload)}


class TestRedisStreamsConsumeLoop:
    """Phase 2B-2: run_redis_consume_loop parity with Kafka consume semantics."""

    @pytest.mark.asyncio
    async def test_heartbeat_ack_on_settled_and_kw_only_parse_profile(self):
        from app.worker.consumer import run_redis_consume_loop

        redis = _FakeRedisStreams(
            initial_entries=[
                _stream_entry(
                    "1-0",
                    {"document_id": "doc-1", "job_id": 10, "parse_profile": "high_precision"},
                )
            ],
            stop_after_empty=2,
        )
        events = []
        beats = []
        settled = []

        async def fake_process(doc_id, job_id, *, parse_profile=None):
            events.append((doc_id, job_id, parse_profile))
            assert redis.acks == [], "XACK must happen only after process completes"
            return True

        with pytest.raises(_Stop):
            await run_redis_consume_loop(
                redis,
                stream_key="s",
                group_name="g",
                consumer_name="w-1",
                dlq_stream="s:dlq",
                maxlen=100,
                reclaim_idle_ms=60_000,
                process=fake_process,
                touch=lambda: beats.append("b"),
                on_settled=lambda: settled.append(1),
                defer_delay=0.0,
            )

        assert redis.groups_created == [("s", "g", "0", True)]
        assert events == [("doc-1", 10, "high_precision")]
        assert redis.acks == ["1-0"]
        assert settled == [1]
        assert len(beats) >= 3

    @pytest.mark.asyncio
    async def test_two_arg_callback_ignores_parse_profile_and_decodes_bytes_entries(self):
        from app.worker.consumer import run_redis_consume_loop

        redis = _FakeRedisStreams(
            initial_entries=[
                (
                    b"1-0",
                    {b"payload": b'{"document_id":"doc-b","job_id":11,"parse_profile":"fast"}'},
                )
            ],
            stop_after_empty=0,
        )
        seen = []

        async def legacy_two_arg(doc_id, job_id):
            seen.append((doc_id, job_id))
            return True

        with pytest.raises(_Stop):
            await run_redis_consume_loop(
                redis,
                stream_key="s",
                group_name="g",
                consumer_name="w-1",
                dlq_stream="s:dlq",
                maxlen=100,
                reclaim_idle_ms=60_000,
                process=legacy_two_arg,
                touch=lambda: None,
            )

        assert seen == [("doc-b", 11)]
        assert redis.acks == ["1-0"]

    @pytest.mark.asyncio
    async def test_poison_entries_are_acked_and_settled(self):
        from app.worker.consumer import run_redis_consume_loop

        redis = _FakeRedisStreams(
            initial_entries=[
                ("1-0", {"payload": "{not-json"}),
                ("2-0", {"payload": '["list-not-dict"]'}),
                _stream_entry("3-0", {"job_id": 9}),
                ("4-0", {}),
            ],
            stop_after_empty=0,
        )
        settled = []

        async def forbidden_process(*a, **kw):
            raise AssertionError("poison entry must not invoke processor")

        with pytest.raises(_Stop):
            await run_redis_consume_loop(
                redis,
                stream_key="s",
                group_name="g",
                consumer_name="w-1",
                dlq_stream="s:dlq",
                maxlen=100,
                reclaim_idle_ms=60_000,
                process=forbidden_process,
                touch=lambda: None,
                on_settled=lambda: settled.append(1),
            )

        assert redis.acks == ["1-0", "2-0", "3-0", "4-0"]
        assert len(settled) == 4

    @pytest.mark.asyncio
    async def test_failure_halts_without_ack_then_pel_drain_retries_on_restart(self):
        from app.worker.consumer import run_redis_consume_loop

        redis = _FakeRedisStreams(
            initial_entries=[_stream_entry("1-0", {"document_id": "doc-bad", "job_id": 5})],
            stop_after_empty=0,
        )
        attempts_seen = 0

        async def fail_then_ok(doc_id, job_id):
            nonlocal attempts_seen
            attempts_seen += 1
            return attempts_seen >= 2

        async def record_one(_job_id):
            return 1

        with pytest.raises(RedeliveryHalt):
            await run_redis_consume_loop(
                redis,
                stream_key="s",
                group_name="g",
                consumer_name="host-123",
                dlq_stream="s:dlq",
                maxlen=100,
                reclaim_idle_ms=60_000,
                process=fail_then_ok,
                touch=lambda: None,
                record_attempt=record_one,
            )

        assert redis.acks == [], "retryable failure must NOT be ACKed"
        assert "1-0" in redis.pel

        settled = []
        with pytest.raises(_Stop):
            await run_redis_consume_loop(
                redis,
                stream_key="s",
                group_name="g",
                consumer_name="host-123",
                dlq_stream="s:dlq",
                maxlen=100,
                reclaim_idle_ms=60_000,
                process=fail_then_ok,
                touch=lambda: None,
                record_attempt=record_one,
                on_settled=lambda: settled.append(1),
            )

        assert attempts_seen == 2
        assert redis.acks == ["1-0"]
        assert settled == [1]

    @pytest.mark.asyncio
    async def test_pel_cursor_drains_tail_entries_when_head_page_is_deferred(self):
        from app.worker.consumer import run_redis_consume_loop
        from app.worker.doc_processor import DEFERRED

        redis = _FakeRedisStreams(
            pending_entries=[
                ("1-0", {"payload": '{"document_id":"d1","job_id":1}'}, "w-1", 0),
                ("2-0", {"payload": '{"document_id":"d2","job_id":2}'}, "w-1", 0),
                ("3-0", {"payload": '{"document_id":"d3","job_id":3}'}, "w-1", 0),
                ("4-0", {"payload": '{"document_id":"d4","job_id":4}'}, "w-1", 0),
            ],
            stop_after_empty=0,
        )
        seen = []

        async def handle(doc_id, job_id):
            seen.append(doc_id)
            if doc_id in ("d1", "d2"):
                return DEFERRED
            return True

        with pytest.raises(_Stop):
            await run_redis_consume_loop(
                redis,
                stream_key="s",
                group_name="g",
                consumer_name="w-1",
                dlq_stream="s:dlq",
                maxlen=100,
                reclaim_idle_ms=60_000,
                max_read_count=2,
                process=handle,
                touch=lambda: None,
                defer_delay=60.0,
                monotonic=lambda: 0.0,
            )

        assert set(seen) == {"d1", "d2", "d3", "d4"}
        assert sorted(redis.acks) == ["3-0", "4-0"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("fail_dlq", [False, True])
    async def test_max_attempts_writes_dlq_and_terminal_acks(self, fail_dlq):
        from app.worker.consumer import run_redis_consume_loop

        redis = _FakeRedisStreams(
            initial_entries=[
                _stream_entry("1-0", {"document_id": "doc-dlq", "job_id": 77}),
                _stream_entry("2-0", {"document_id": "doc-ok", "job_id": 78}),
            ],
            fail_dlq=fail_dlq,
            stop_after_empty=0,
        )
        seen = []
        settled = []

        async def handle(doc_id, job_id):
            seen.append(doc_id)
            if doc_id == "doc-dlq":
                raise RuntimeError("boom")
            return True

        async def exhaust(_job_id):
            return MAX_DELIVERY_ATTEMPTS

        with pytest.raises(_Stop):
            await run_redis_consume_loop(
                redis,
                stream_key="s",
                group_name="g",
                consumer_name="w-1",
                dlq_stream="s:dlq",
                maxlen=200,
                reclaim_idle_ms=60_000,
                process=handle,
                touch=lambda: None,
                record_attempt=exhaust,
                on_settled=lambda: settled.append(1),
            )

        assert seen == ["doc-dlq", "doc-ok"]
        assert redis.acks == ["1-0", "2-0"]
        assert len(settled) == 2
        if not fail_dlq:
            assert len(redis.dlq) == 1
            dlq_stream, fields, maxlen, approximate = redis.dlq[0]
            assert dlq_stream == "s:dlq"
            assert maxlen == 200 and approximate is True
            assert fields["document_id"] == "doc-dlq"
            assert fields["job_id"] == "77"
            assert fields["entry_id"] == "1-0"
            assert int(fields["attempts"]) == MAX_DELIVERY_ATTEMPTS
            assert fields["reason"] == "max_delivery_attempts"
            assert fields["failed_at"]
            assert '"doc-dlq"' in fields["payload"]

    @pytest.mark.asyncio
    async def test_deferred_cross_batch_fifo_due_gating_and_no_duplicate_ack(self):
        from app.worker.consumer import run_redis_consume_loop
        from app.worker.doc_processor import DEFERRED

        now = [0.0]

        def _advance_clock(empty_count: int) -> None:
            # First empty read: still BEFORE defer_delay (1.0s) -> must NOT retry 1-0 yet.
            # Second empty read: jump past defer_delay -> 1-0 retries, then 2-0 runs in order.
            now[0] = 0.5 if empty_count == 1 else 2.0

        redis = _FakeRedisStreams(
            scripted_new_batches=[
                [
                    _stream_entry("1-0", {"document_id": "doc-a", "job_id": 1}),
                    _stream_entry("3-0", {"document_id": "doc-b", "job_id": 3}),
                ],
                [],  # triggers on_empty_read(1) -> now=0.5 (not due yet)
                [
                    _stream_entry("2-0", {"document_id": "doc-a", "job_id": 2})
                ],  # cross-batch arrival
                [],  # triggers on_empty_read(2) -> now=2.0 (now due)
            ],
            on_empty_read=_advance_clock,
            stop_after_empty=5,
        )
        calls = []
        records = []

        async def handle(doc_id, job_id):
            calls.append((doc_id, job_id, now[0]))
            if job_id == 1 and now[0] < 1.0:
                return DEFERRED
            return True

        async def record_attempt(job_id):
            records.append(job_id)
            return 1

        with pytest.raises(_Stop):
            await run_redis_consume_loop(
                redis,
                stream_key="s",
                group_name="g",
                consumer_name="w-1",
                dlq_stream="s:dlq",
                maxlen=100,
                reclaim_idle_ms=60_000,
                process=handle,
                touch=lambda: None,
                record_attempt=record_attempt,
                concurrency=2,
                defer_delay=1.0,
                monotonic=lambda: now[0],
            )

        assert records == [], "DEFERRED must not consume retry budget"
        # doc-b must settle while doc-a is still deferred at t=0.0
        assert ("doc-b", 3, 0.0) in calls
        # doc-a job 1 must NOT retry at t=0.5, and cross-batch job 2 MUST wait behind job 1
        doc_a_calls = [(jid, t) for did, jid, t in calls if did == "doc-a"]
        assert doc_a_calls == [(1, 0.0), (1, 2.0), (2, 2.0)]
        assert len(redis.acks) == 3
        assert sorted(redis.acks) == ["1-0", "2-0", "3-0"]

    @pytest.mark.asyncio
    async def test_different_docs_concurrent_same_doc_sequential(self):
        import asyncio

        from app.worker.consumer import run_redis_consume_loop

        redis = _FakeRedisStreams(
            initial_entries=[
                _stream_entry("1-0", {"document_id": "doc-a", "job_id": 1}),
                _stream_entry("2-0", {"document_id": "doc-a", "job_id": 2}),
                _stream_entry("3-0", {"document_id": "doc-b", "job_id": 3}),
            ],
            stop_after_empty=0,
        )
        both_docs = asyncio.Event()
        seen_docs = set()
        doc_a_order = []
        active_per_doc: dict[str, int] = {}

        async def handle(doc_id, job_id):
            active_per_doc[doc_id] = active_per_doc.get(doc_id, 0) + 1
            assert active_per_doc[doc_id] == 1, "same doc must never run concurrently"
            try:
                seen_docs.add(doc_id)
                if seen_docs == {"doc-a", "doc-b"}:
                    both_docs.set()
                await asyncio.wait_for(both_docs.wait(), timeout=1.0)
                if doc_id == "doc-a":
                    doc_a_order.append(job_id)
                return True
            finally:
                active_per_doc[doc_id] -= 1

        with pytest.raises(_Stop):
            await run_redis_consume_loop(
                redis,
                stream_key="s",
                group_name="g",
                consumer_name="w-1",
                dlq_stream="s:dlq",
                maxlen=100,
                reclaim_idle_ms=60_000,
                process=handle,
                touch=lambda: None,
                concurrency=2,
            )

        assert doc_a_order == [1, 2]
        assert sorted(redis.acks) == ["1-0", "2-0", "3-0"]

    @pytest.mark.asyncio
    async def test_xautoclaim_cursor_advances_and_respects_idle_threshold(self):
        from app.worker.consumer import run_redis_consume_loop

        redis = _FakeRedisStreams(
            pending_entries=[
                ("1-0", {"payload": '{"document_id": "doc-fresh", "job_id": 1}'}, "live-w", 1_000),
                (
                    "9-0",
                    {"payload": '{"document_id": "doc-orphan", "job_id": 99}'},
                    "dead-worker",
                    400_000,
                ),
            ],
            stop_after_empty=2,
        )
        handled = []

        async def handle(doc_id, job_id):
            handled.append((doc_id, job_id))
            return True

        with pytest.raises(_Stop):
            await run_redis_consume_loop(
                redis,
                stream_key="s",
                group_name="g",
                consumer_name="alive-worker",
                dlq_stream="s:dlq",
                maxlen=100,
                reclaim_idle_ms=60_000,
                reclaim_interval=0.0,
                max_read_count=1,
                process=handle,
                touch=lambda: None,
            )

        assert handled == [("doc-orphan", 99)], "fresh entry must not be stolen"
        assert redis.acks == ["9-0"]
        assert len(redis.xautoclaim_calls) >= 2
        assert redis.xautoclaim_calls[0][2] == "0-0"
        assert redis.xautoclaim_calls[1][2] == "9-0"

    @pytest.mark.asyncio
    async def test_xautoclaim_transient_error_retries_while_unknown_command_disables(self, caplog):
        import logging

        from app.worker.consumer import run_redis_consume_loop

        # Transient TimeoutError must NOT disable XAUTOCLAIM.
        redis_transient = _FakeRedisStreams(
            pending_entries=[
                (
                    "5-0",
                    {"payload": '{"document_id": "doc-retry", "job_id": 5}'},
                    "dead-w",
                    400_000,
                )
            ],
            xautoclaim_errors=[TimeoutError("redis blip")],
            stop_after_empty=2,
        )
        handled = []
        with caplog.at_level(logging.WARNING):
            with pytest.raises(_Stop):
                await run_redis_consume_loop(
                    redis_transient,
                    stream_key="s",
                    group_name="g",
                    consumer_name="w-1",
                    dlq_stream="s:dlq",
                    maxlen=100,
                    reclaim_idle_ms=60_000,
                    reclaim_interval=0.0,
                    process=lambda d, j: (handled.append(d) or True) and _async_true(),
                    touch=lambda: None,
                )
        assert handled == ["doc-retry"]
        assert len(redis_transient.xautoclaim_calls) >= 2

        # Unknown command (Redis < 6.2) disables XAUTOCLAIM gracefully and continues reading '>'.
        redis_old = _FakeRedisStreams(
            initial_entries=[_stream_entry("2-0", {"document_id": "doc-new", "job_id": 2})],
            disable_xautoclaim=True,
            stop_after_empty=1,
        )
        seen_old = []

        async def handle_old(doc_id, job_id):
            seen_old.append(doc_id)
            return True

        caplog.clear()
        with caplog.at_level(logging.WARNING):
            with pytest.raises(_Stop):
                await run_redis_consume_loop(
                    redis_old,
                    stream_key="s",
                    group_name="g",
                    consumer_name="w-1",
                    dlq_stream="s:dlq",
                    maxlen=100,
                    reclaim_idle_ms=60_000,
                    reclaim_interval=0.0,
                    process=handle_old,
                    touch=lambda: None,
                )
        assert seen_old == ["doc-new"]
        assert len(redis_old.xautoclaim_calls) == 1
        assert any("unsupported" in r.message.lower() for r in caplog.records)

    def test_worker_consumer_name_stable_in_process(self):
        from app.worker.consumer import _worker_consumer_name

        assert _worker_consumer_name() == _worker_consumer_name()
        assert "-" in _worker_consumer_name()


async def _async_true() -> bool:
    return True


class TestConsumeTransportDispatch:
    """Phase 2B-2: consume() routing across kafka, redis_streams, and auto modes."""

    @pytest.mark.asyncio
    async def test_consume_redis_streams_skips_kafka_wires_session_and_cleans_up(self, monkeypatch):
        import app.worker.consumer as consumer_mod
        from app.core.config import settings
        from app.worker.consumer import ProgressTracker

        cleaned = []
        proc_calls = []
        captured_kwargs = {}

        async def fake_redis_loop(client, **kwargs):
            captured_kwargs["client"] = client
            captured_kwargs.update(kwargs)

        async def fake_proc(doc_id, job_id, *, on_progress=None, parse_profile=None):
            proc_calls.append((doc_id, job_id, on_progress, parse_profile))
            return True

        async def fake_shutdown():
            cleaned.append("shutdown")

        def fake_beat():
            return None

        tracker = ProgressTracker()
        monkeypatch.setattr(settings, "QUEUE_TRANSPORT", "redis_streams")
        monkeypatch.setattr(settings, "EMAIL_OUTBOX_DRAIN_ENABLED", False)
        monkeypatch.setattr(
            consumer_mod,
            "AIOKafkaConsumer",
            lambda *a, **kw: (_ for _ in ()).throw(AssertionError("kafka must not be constructed")),
        )
        monkeypatch.setattr("app.core.redis.get_redis", AsyncMock(return_value="fake-redis"))
        monkeypatch.setattr(consumer_mod, "run_redis_consume_loop", fake_redis_loop)
        monkeypatch.setattr(consumer_mod.processor, "process", fake_proc)
        monkeypatch.setattr(consumer_mod, "touch_heartbeat", fake_beat)
        monkeypatch.setattr(consumer_mod, "shutdown_loop_resources", fake_shutdown)

        await consumer_mod.consume(progress=tracker)

        assert captured_kwargs["client"] == "fake-redis"
        captured_kwargs["on_settled"]()
        assert tracker.settled == 1
        await captured_kwargs["process"]("doc-x", 9, parse_profile="hp")
        assert proc_calls == [("doc-x", 9, fake_beat, "hp")]
        assert cleaned == ["shutdown"]

    @pytest.mark.asyncio
    async def test_consume_kafka_mode_does_not_fallback_when_start_fails(self, monkeypatch):
        import app.worker.consumer as consumer_mod
        from app.core.config import settings

        events = []

        class _BrokenKafka:
            def __init__(self, *a, **kw):
                pass

            async def start(self):
                events.append("kafka_start")
                raise RuntimeError("kafka unreachable")

            async def stop(self):
                events.append("kafka_stop")

        monkeypatch.setattr(settings, "QUEUE_TRANSPORT", "kafka")
        monkeypatch.setattr(settings, "EMAIL_OUTBOX_DRAIN_ENABLED", False)
        monkeypatch.setattr(consumer_mod, "AIOKafkaConsumer", _BrokenKafka)
        monkeypatch.setattr(
            "app.core.redis.get_redis",
            AsyncMock(side_effect=AssertionError("kafka mode must not touch redis")),
        )
        monkeypatch.setattr(consumer_mod, "shutdown_loop_resources", AsyncMock())

        await consumer_mod.consume()
        assert events == ["kafka_start", "kafka_stop"]

    @pytest.mark.asyncio
    async def test_consume_auto_falls_back_to_redis_when_kafka_start_fails(self, monkeypatch):
        import app.worker.consumer as consumer_mod
        from app.core.config import settings

        events = []

        class _BrokenKafka:
            def __init__(self, *a, **kw):
                events.append("kafka_init")

            async def start(self):
                events.append("kafka_start")
                raise RuntimeError("kafka unreachable")

            async def stop(self):
                events.append("kafka_stop")

        async def fake_redis_loop(client, **kwargs):
            events.append(("redis_loop", client))

        monkeypatch.setattr(settings, "QUEUE_TRANSPORT", "auto")
        monkeypatch.setattr(settings, "EMAIL_OUTBOX_DRAIN_ENABLED", False)
        monkeypatch.setattr(consumer_mod, "AIOKafkaConsumer", _BrokenKafka)
        monkeypatch.setattr("app.core.redis.get_redis", AsyncMock(return_value="fake-redis"))
        monkeypatch.setattr(consumer_mod, "run_redis_consume_loop", fake_redis_loop)
        monkeypatch.setattr(consumer_mod, "touch_heartbeat", lambda: None)
        monkeypatch.setattr(consumer_mod, "shutdown_loop_resources", AsyncMock())

        await consumer_mod.consume()

        assert events.count("kafka_stop") == 1, "failed Kafka consumer must be stopped exactly once"
        assert ("redis_loop", "fake-redis") in events

    @pytest.mark.asyncio
    async def test_consume_auto_companion_transient_error_keeps_kafka_alive_and_retries(
        self, monkeypatch
    ):
        import asyncio

        import app.worker.consumer as consumer_mod
        from app.core.config import settings

        redis_attempts = 0
        kafka_finished = False
        sems = []

        class _OkKafka:
            def __init__(self, *a, **kw):
                pass

            async def start(self):
                return None

            async def stop(self):
                return None

        async def fake_kafka_loop(consumer, **kwargs):
            nonlocal kafka_finished
            sems.append(kwargs.get("semaphore"))
            await asyncio.sleep(0.06)
            kafka_finished = True

        async def fake_redis_loop(client, **kwargs):
            nonlocal redis_attempts
            sems.append(kwargs.get("semaphore"))
            redis_attempts += 1
            if redis_attempts == 1:
                raise RuntimeError("transient redis blip")
            await asyncio.sleep(10)

        monkeypatch.setattr(settings, "QUEUE_TRANSPORT", "auto")
        monkeypatch.setattr(settings, "EMAIL_OUTBOX_DRAIN_ENABLED", False)
        monkeypatch.setattr(consumer_mod, "_AUTO_COMPANION_RETRY_SECONDS", 0.01)
        monkeypatch.setattr(consumer_mod, "AIOKafkaConsumer", _OkKafka)
        monkeypatch.setattr(consumer_mod, "run_consume_loop", fake_kafka_loop)
        monkeypatch.setattr("app.core.redis.get_redis", AsyncMock(return_value="fake-redis"))
        monkeypatch.setattr(consumer_mod, "run_redis_consume_loop", fake_redis_loop)
        monkeypatch.setattr(consumer_mod, "touch_heartbeat", lambda: None)
        monkeypatch.setattr(consumer_mod, "shutdown_loop_resources", AsyncMock())

        await consumer_mod.consume()

        assert kafka_finished is True
        assert redis_attempts >= 2, "companion must retry after transient error"
        assert len(sems) >= 2 and sems[0] is not None and sems[0] is sems[1]

    @pytest.mark.asyncio
    async def test_consume_auto_companion_halt_cancels_kafka_and_external_cancel_stops_both(
        self, monkeypatch
    ):
        import asyncio

        import app.worker.consumer as consumer_mod
        from app.core.config import settings

        order = []

        class _OkKafka:
            def __init__(self, *a, **kw):
                pass

            async def start(self):
                return None

            async def stop(self):
                order.append("kafka_stop")

        async def slow_kafka(consumer, **kwargs):
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                order.append("kafka_cancelled")
                raise

        async def halting_redis(client, **kwargs):
            await asyncio.sleep(0.01)
            raise RedeliveryHalt("redis doc failed")

        async def fake_shutdown():
            order.append("shutdown")

        monkeypatch.setattr(settings, "QUEUE_TRANSPORT", "auto")
        monkeypatch.setattr(settings, "EMAIL_OUTBOX_DRAIN_ENABLED", False)
        monkeypatch.setattr(consumer_mod, "AIOKafkaConsumer", _OkKafka)
        monkeypatch.setattr(consumer_mod, "run_consume_loop", slow_kafka)
        monkeypatch.setattr("app.core.redis.get_redis", AsyncMock(return_value="fake-redis"))
        monkeypatch.setattr(consumer_mod, "run_redis_consume_loop", halting_redis)
        monkeypatch.setattr(consumer_mod, "touch_heartbeat", lambda: None)
        monkeypatch.setattr(consumer_mod, "shutdown_loop_resources", fake_shutdown)

        with pytest.raises(RedeliveryHalt, match="redis doc failed"):
            await consumer_mod.consume()
        assert "kafka_cancelled" in order
        assert order.index("kafka_cancelled") < order.index("kafka_stop")

        # Now test external CancelledError stops BOTH kafka_task and companion_task before stop().
        order.clear()

        async def slow_redis(client, **kwargs):
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                order.append("redis_cancelled")
                raise

        monkeypatch.setattr(consumer_mod, "run_redis_consume_loop", slow_redis)
        task = asyncio.create_task(consumer_mod.consume())
        await asyncio.sleep(0.02)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert "kafka_cancelled" in order and "redis_cancelled" in order
        assert order.index("kafka_cancelled") < order.index("kafka_stop")
        assert order.index("redis_cancelled") < order.index("kafka_stop")
        assert order.index("kafka_stop") < order.index("shutdown")

    @pytest.mark.asyncio
    @pytest.mark.parametrize("halt_on", ["kafka", "companion"])
    async def test_consume_auto_simultaneous_completion_prioritizes_redelivery_halt(
        self, monkeypatch, halt_on
    ):
        import asyncio

        import app.worker.consumer as consumer_mod
        from app.core.config import settings

        class _OkKafka:
            def __init__(self, *a, **kw):
                pass

            async def start(self):
                return None

            async def stop(self):
                return None

        async def _finish_both():
            await asyncio.sleep(0)

        async def fake_kafka_loop(consumer, **kwargs):
            await _finish_both()
            if halt_on == "kafka":
                raise RedeliveryHalt("kafka halt must win")
            raise RuntimeError("transient kafka error")

        async def fake_companion(progress, *, shared_semaphore, retry_delay=None):
            await _finish_both()
            if halt_on == "companion":
                raise RedeliveryHalt("companion halt must win")
            raise RuntimeError("fatal companion error")

        real_wait = asyncio.wait

        async def _wait_all(fs, **kwargs):
            # Force BOTH tasks into done simultaneously to truly exercise priority selection.
            return await real_wait(fs, return_when=asyncio.ALL_COMPLETED)

        monkeypatch.setattr(settings, "QUEUE_TRANSPORT", "auto")
        monkeypatch.setattr(settings, "EMAIL_OUTBOX_DRAIN_ENABLED", False)
        monkeypatch.setattr(consumer_mod, "AIOKafkaConsumer", _OkKafka)
        monkeypatch.setattr(consumer_mod, "run_consume_loop", fake_kafka_loop)
        monkeypatch.setattr(consumer_mod, "_auto_redis_companion", fake_companion)
        monkeypatch.setattr(consumer_mod.asyncio, "wait", _wait_all)
        monkeypatch.setattr(consumer_mod, "touch_heartbeat", lambda: None)
        monkeypatch.setattr(consumer_mod, "shutdown_loop_resources", AsyncMock())

        expected = "kafka halt must win" if halt_on == "kafka" else "companion halt must win"
        with pytest.raises(RedeliveryHalt, match=expected):
            await consumer_mod.consume()

    @pytest.mark.asyncio
    async def test_periodic_xautoclaim_dedups_against_due_deferred_entry_and_clamps_block(self):
        from app.worker.consumer import run_redis_consume_loop
        from app.worker.doc_processor import DEFERRED

        now = [0.0]

        def _tick_clock(empty_count: int) -> None:
            # First empty read: still deferred (0.5 < 5.0) -> checks block_ms clamping.
            # Second empty read: jump past BOTH defer_delay (5.0) AND reclaim_interval (30.0).
            now[0] = 0.5 if empty_count == 1 else 35.0

        redis = _FakeRedisStreams(
            initial_entries=[_stream_entry("1-0", {"document_id": "doc-dup", "job_id": 1})],
            on_empty_read=_tick_clock,
            stop_after_empty=3,
        )
        seen = []
        settled = []

        async def handle(doc_id, job_id):
            seen.append((doc_id, now[0]))
            if now[0] < 5.0:
                return DEFERRED
            # Make entry appear idle enough for XAUTOCLAIM when clock reaches 35.0.
            return True

        # Ensure 1-0 has idle_ms >= reclaim_idle_ms once placed in PEL.
        orig_xread = redis.xreadgroup

        async def _aging_xread(*args, **kwargs):
            res = await orig_xread(*args, **kwargs)
            if "1-0" in redis.pel:
                raw_id, fields, owner, _idle = redis.pel["1-0"]
                redis.pel["1-0"] = (raw_id, fields, owner, 400_000)
            return res

        redis.xreadgroup = _aging_xread

        with pytest.raises(_Stop):
            await run_redis_consume_loop(
                redis,
                stream_key="s",
                group_name="g",
                consumer_name="w-1",
                dlq_stream="s:dlq",
                maxlen=100,
                reclaim_idle_ms=60_000,
                poll_timeout_ms=5000,
                reclaim_interval=30.0,
                defer_delay=5.0,
                monotonic=lambda: now[0],
                process=handle,
                touch=lambda: None,
                on_settled=lambda: settled.append(1),
            )

        # Clamped block_ms while waiting for due_at=5.0 at t=0.5 should be 4500 (< 5000).
        assert any(b is not None and 50 <= b < 5000 for b in redis.block_calls)
        # XAUTOCLAIM ran on the same tick that popped deferred 1-0, yet 1-0 processed/ACKed ONCE.
        assert seen == [("doc-dup", 0.0), ("doc-dup", 35.0)]
        assert redis.acks == ["1-0"]
        assert settled == [1]
        assert redis.xautoclaim_calls, "periodic XAUTOCLAIM must have fired at t=35.0"

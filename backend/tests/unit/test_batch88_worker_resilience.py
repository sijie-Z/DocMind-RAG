"""批次八十-八 E2E blocker 修复回归：

1. Windows worker 不得强制 ``WindowsSelectorEventLoopPolicy``（Selector 循环
   不支持 ``asyncio.create_subprocess_exec``，会让 ``parse_pdf_isolated`` 对
   所有 PDF 抛 ``NotImplementedError``，文档 FAILED 且 ``parse_error`` 为空）。
2. 进程内 ``supervise`` 跨 ``asyncio.run`` 重投时，必须在旧循环关闭前释放
   绑定旧循环的全局客户端/锁；并且本进程上一轮遗留的孤儿文档锁要被立即
   CAS 接管，而不是等 180s TTL 阻塞整个分区。
3. 连续 halt 计数必须在观察到已提交进展（成功或死信）后重置：10 个连续
   损坏 PDF 在同一进程内全部死信并继续，不触发 ``MAX_CONSECUTIVE_HALTS`` 退出。
"""

from __future__ import annotations

import asyncio
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import app.worker.consumer as consumer_mod
from app.worker.consumer import (
    MAX_DELIVERY_ATTEMPTS,
    ProgressTracker,
    RedeliveryHalt,
    run_consume_loop,
    supervise,
)
from app.worker.loop_resources import shutdown_loop_resources


def _noop_sleep(_: float) -> None:
    return None


def _stub_non_redis_cleanup(monkeypatch) -> None:
    async def _noop_async() -> None:
        return None

    def _noop_sync() -> None:
        return None

    monkeypatch.setattr("app.core.database.close_db", _noop_async)
    monkeypatch.setattr("app.core.elasticsearch.close_elasticsearch", _noop_async)
    monkeypatch.setattr("app.services.embedding_service.embedding_service.aclose", _noop_async)
    monkeypatch.setattr("app.dependencies.close_rag_clients", _noop_async)
    monkeypatch.setattr("app.core.llm_failfast.close_failover_clients", _noop_async)
    monkeypatch.setattr("app.services.organization_settings_service.reset_quota_caches", _noop_sync)


# ---------------------------------------------------------------------------
# 1. Windows event-loop policy / PDF isolation
# ---------------------------------------------------------------------------


def test_start_worker_does_not_force_selector_policy_on_windows(monkeypatch):
    import start_worker

    policy_calls: list[object] = []
    monkeypatch.setattr(start_worker.sys, "platform", "win32")
    monkeypatch.setattr(start_worker.asyncio, "set_event_loop_policy", policy_calls.append)
    monkeypatch.setattr(start_worker, "supervise", lambda runner, **kwargs: 0)
    monkeypatch.setattr(start_worker, "consume", lambda **kwargs: None)

    assert start_worker.main() == 0
    assert policy_calls == [], (
        "start_worker 不得在 Windows 上强制 Selector 事件循环（不支持子进程，PDF 解析全失败）"
    )


def test_consumer_main_does_not_force_selector_policy_on_windows(monkeypatch):
    policy_calls: list[object] = []
    monkeypatch.setattr(consumer_mod.sys, "platform", "win32")
    monkeypatch.setattr(consumer_mod.asyncio, "set_event_loop_policy", policy_calls.append)
    monkeypatch.setattr(consumer_mod, "supervise", lambda runner, **kwargs: 0)
    monkeypatch.setattr(consumer_mod, "consume", lambda **kwargs: None)

    assert consumer_mod.main() == 0
    assert policy_calls == [], "consumer __main__ 不得在 Windows 上强制 Selector 事件循环"


def test_parse_pdf_isolated_works_on_default_worker_loop():
    """默认策略（Windows = ProactorEventLoop）下 PDF 子进程隔离必须可用。"""
    from app.services.document_parser import parse_pdf_isolated

    pdf = Path(__file__).resolve().parents[3] / "docs" / "evidence" / "QUALITY-1page.pdf"
    if not pdf.exists():
        pytest.skip("仓库内缺少 docs/evidence/QUALITY-1page.pdf")

    async def _run():
        loop = asyncio.get_running_loop()
        if sys.platform == "win32":
            assert not isinstance(loop, asyncio.SelectorEventLoop), (
                "Windows worker 必须使用支持子进程的 Proactor/默认事件循环"
            )
        return await parse_pdf_isolated(str(pdf), "auto", timeout_seconds=90)

    result = asyncio.run(_run())
    assert result["chunks"], "隔离 PDF worker 必须返回分块"
    assert result["content"].strip()


# ---------------------------------------------------------------------------
# 2. Loop-bound resource lifecycle across asyncio.run cycles
# ---------------------------------------------------------------------------


def test_consume_shutdown_closes_resources_inside_loop_before_loop_closes(monkeypatch):
    events: list[tuple[str, asyncio.AbstractEventLoop]] = []

    def _async_closer(name: str):
        async def _closer() -> None:
            loop = asyncio.get_running_loop()
            assert not loop.is_closed()
            events.append((name, loop))

        return _closer

    def _sync_reset(name: str):
        def _reset() -> None:
            loop = asyncio.get_running_loop()
            assert not loop.is_closed()
            events.append((name, loop))

        return _reset

    expected = [
        "database",
        "redis",
        "elasticsearch",
        "embedding",
        "rag_clients",
        "llm_failover",
        "quota_locks",
        "processor_locks",
    ]
    monkeypatch.setattr("app.core.database.close_db", _async_closer("database"))
    monkeypatch.setattr("app.core.redis.close_redis", _async_closer("redis"))
    monkeypatch.setattr(
        "app.core.elasticsearch.close_elasticsearch", _async_closer("elasticsearch")
    )
    monkeypatch.setattr(
        "app.services.embedding_service.embedding_service.aclose",
        _async_closer("embedding"),
    )
    monkeypatch.setattr("app.dependencies.close_rag_clients", _async_closer("rag_clients"))
    monkeypatch.setattr(
        "app.core.llm_failfast.close_failover_clients", _async_closer("llm_failover")
    )
    monkeypatch.setattr(
        "app.services.organization_settings_service.reset_quota_caches",
        _sync_reset("quota_locks"),
    )
    monkeypatch.setattr(
        "app.worker.doc_processor.reset_process_lock_registry",
        _sync_reset("processor_locks"),
    )

    class _FailingKafka:
        def __init__(self, *args, **kwargs):
            pass

        async def start(self):
            raise RuntimeError("start failed for shutdown wiring test")

        async def stop(self):
            return None

    monkeypatch.setattr(consumer_mod, "AIOKafkaConsumer", _FailingKafka)
    monkeypatch.setattr(consumer_mod, "start_email_outbox_drain", lambda: None)

    from app.worker import consumer as consumer_module

    cycles: list[list[tuple[str, asyncio.AbstractEventLoop]]] = []
    for _ in range(2):
        start = len(events)
        asyncio.run(consumer_module.consume())
        cycles.append(events[start:])

    for cycle in cycles:
        assert [name for name, _ in cycle] == expected, "所有循环绑定资源必须按序收口"
        loops = {id(loop) for _, loop in cycle}
        assert len(loops) == 1, "同一次 consume 的资源必须在同一个事件循环内关闭"
    assert len({id(loop) for _, loop in cycles[0]}) == 1
    first_loop = cycles[0][0][1]
    second_loop = cycles[1][0][1]
    assert first_loop is not second_loop, "两次 asyncio.run 各自拥有新的事件循环"
    assert first_loop.is_closed() and second_loop.is_closed()


class _LoopBoundRedis:
    """最小 Redis 替身：记录创建它的循环，跨循环/关闭后使用即抛 Event loop is closed。"""

    def __init__(self, store: dict[str, str]):
        self.loop = asyncio.get_running_loop()
        self.store = store
        self.closed = False
        self.close_loop: asyncio.AbstractEventLoop | None = None

    def _check(self) -> None:
        running = asyncio.get_running_loop()
        if self.closed or self.loop is not running or self.loop.is_closed():
            raise RuntimeError("Event loop is closed")

    async def ping(self) -> bool:
        self._check()
        return True

    async def close(self) -> None:
        self._check()
        self.closed = True
        self.close_loop = asyncio.get_running_loop()

    async def set(self, key, value, nx=False, ex=None):
        self._check()
        if nx and key in self.store:
            return None
        self.store[key] = value
        return True

    async def get(self, key):
        self._check()
        return self.store.get(key)

    async def exists(self, key):
        self._check()
        return 1 if key in self.store else 0

    async def delete(self, key):
        self._check()
        return 1 if self.store.pop(key, None) is not None else 0

    async def eval(self, script, numkeys, *args):
        self._check()
        key, *rest = args
        if "redis.call('set'" in script:
            if self.store.get(key) == rest[0]:
                self.store[key] = rest[1]
                return 1
            return 0
        if "redis.call('expire'" in script:
            return 1 if self.store.get(key) == rest[0] else 0
        if "redis.call('del'" in script:
            if self.store.get(key) == rest[0]:
                self.store.pop(key, None)
                return 1
            return 0
        raise AssertionError(f"unexpected eval script: {script}")


def test_supervise_reinitializes_loop_bound_redis_across_asyncio_run_cycles(monkeypatch):
    import app.core.redis as redis_mod
    import app.worker.doc_processor as dp_mod

    store: dict[str, str] = {}
    created: list[_LoopBoundRedis] = []

    def _factory(*args, **kwargs):
        client = _LoopBoundRedis(store)
        created.append(client)
        return client

    monkeypatch.setattr(redis_mod.redis, "Redis", _factory)
    monkeypatch.setattr(redis_mod._holder, "_client", None)
    _stub_non_redis_cleanup(monkeypatch)
    dp_mod.reset_process_lock_registry()

    acquired_per_cycle: list[object] = []

    class _Runner:
        calls = 0

        def __call__(self) -> None:
            self.calls += 1

            async def _use_lock_and_shutdown():
                processor = dp_mod.DocumentProcessor()
                acquired = await processor._acquire_processing_lock("doc-loop")
                if acquired is True:
                    await processor._release_processing_lock("doc-loop")
                await shutdown_loop_resources()
                return acquired

            acquired_per_cycle.append(asyncio.run(_use_lock_and_shutdown()))
            if self.calls == 1:
                # 模拟第一轮处理失败：supervise 在同一进程里用新 asyncio.run 重投。
                raise RedeliveryHalt("simulated corrupt document after first loop")

    assert supervise(_Runner(), sleep=_noop_sleep) == 0
    assert acquired_per_cycle == [True, True], (
        "每次 asyncio.run 都必须拿到可用的（重新初始化的）Redis 锁客户端"
    )
    assert len(created) == 2, "关闭旧客户端后下一次循环必须新建客户端"
    assert created[0] is not created[1]
    assert created[0].loop is not created[1].loop
    assert created[0].closed and created[0].close_loop is created[0].loop
    assert created[1].closed and created[1].close_loop is created[1].loop
    assert "doc:doc-loop:processing" not in store, "正常释放后不得留下幻影锁"
    assert created[0].closed


def test_real_async_engine_survives_two_asyncio_run_cycles_with_dispose_inside_loop(
    tmp_path, monkeypatch
):
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine

    import app.core.database as db_mod

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'batch88.db'}")
    monkeypatch.setattr(db_mod, "engine", engine)
    _stub_non_redis_cleanup(monkeypatch)

    async def _noop_redis_close() -> None:
        return None

    monkeypatch.setattr("app.core.redis.close_redis", _noop_redis_close)
    # 只让 close_db 走真实实现（engine.dispose 必须发生在当前事件循环内）。
    real_close_db = _RealCloseDb(engine)
    monkeypatch.setattr(db_mod, "close_db", real_close_db)

    loops: list[asyncio.AbstractEventLoop] = []

    async def _cycle() -> None:
        loops.append(asyncio.get_running_loop())
        async with engine.connect() as conn:
            assert (await conn.execute(text("SELECT 1"))).scalar() == 1
        await shutdown_loop_resources()

    asyncio.run(_cycle())
    asyncio.run(_cycle())

    assert len(loops) == 2 and loops[0] is not loops[1]
    assert real_close_db.loops == loops, (
        "close_db/engine.dispose 必须在每次 asyncio.run 自己的事件循环内、关闭前执行"
    )
    assert real_close_db.dispose_calls == 2


class _RealCloseDb:
    """委托真实 ``engine.dispose()``，同时记录 dispose 时所在循环仍存活。"""

    def __init__(self, engine) -> None:
        self.engine = engine
        self.loops: list[asyncio.AbstractEventLoop] = []
        self.dispose_calls = 0

    async def __call__(self) -> None:
        loop = asyncio.get_running_loop()
        assert not loop.is_closed()
        self.loops.append(loop)
        self.dispose_calls += 1
        await self.engine.dispose()


@pytest.mark.asyncio
async def test_same_worker_orphan_lock_is_taken_over_without_waiting_ttl(monkeypatch):
    import app.core.redis as redis_mod
    import app.worker.doc_processor as dp_mod

    dp_mod.reset_process_lock_registry()
    fake = _LoopBoundRedis({})
    # 允许当前测试循环直接使用；只验证锁接管语义。
    fake.loop = asyncio.get_running_loop()

    async def _fake_get_redis():
        return fake

    monkeypatch.setattr(redis_mod, "get_redis", _fake_get_redis)

    doc_id = "doc-orphan"
    key = f"doc:{doc_id}:processing"
    stale_token = "stale-token-from-previous-loop"
    fake.store[key] = dp_mod._lock_value(stale_token)

    processor = dp_mod.DocumentProcessor()
    started = time.monotonic()
    assert await processor._acquire_processing_lock(doc_id) is True, (
        "本进程上一轮遗留的孤儿锁必须立即 CAS 接管，不得等 180s TTL"
    )
    assert time.monotonic() - started < 1.0
    assert stale_token not in fake.store[key]
    assert fake.store[key].startswith(dp_mod._WORKER_ID + "|")
    assert dp_mod._PROCESS_ACTIVE_LOCKS[doc_id] == processor._lock_tokens[doc_id]

    # 同进程并发重复投递：活跃 token 仍在登记表 → 不得抢锁（必须 DEFERRED）。
    other = dp_mod.DocumentProcessor()
    assert await other._acquire_processing_lock(doc_id) is False

    await processor._release_processing_lock(doc_id)
    assert key not in fake.store
    assert doc_id not in dp_mod._PROCESS_ACTIVE_LOCKS
    dp_mod.reset_process_lock_registry()


# ---------------------------------------------------------------------------
# 3. Consecutive halt budget resets after progress; 10 corrupt docs survive
# ---------------------------------------------------------------------------


def test_supervise_resets_halt_count_when_progress_observed():
    progress = ProgressTracker()
    calls = 0

    def runner() -> None:
        nonlocal calls
        calls += 1
        if calls <= 3:
            progress.mark()  # 每次 halt 前均已有消息了结（进展）
            raise RedeliveryHalt(f"bad doc {calls}")

    # max_halts=1：若不在进展后重置，第 2 次 halt 就会退出返回 1。
    assert supervise(runner, max_halts=1, sleep=_noop_sleep, progress=progress) == 0
    assert calls == 4


def test_supervise_observes_default_progress_tracker_without_explicit_wiring():
    """直接 supervise(lambda: asyncio.run(consume())) 也能观察到进展重置。"""
    calls = 0

    def runner() -> None:
        nonlocal calls
        calls += 1
        if calls <= 2:
            consumer_mod._DEFAULT_PROGRESS.mark()
            raise RedeliveryHalt(f"bad doc {calls}")

    assert supervise(runner, max_halts=1, sleep=_noop_sleep) == 0
    assert calls == 3


class _Done(Exception):
    """测试脚本耗尽哨兵。"""


class _Broker:
    def __init__(self, records: list[dict]) -> None:
        self.records = records
        self.committed = 0
        self.commits: list[int] = []


class _ResumeConsumer:
    """按已提交位点重投的 Kafka 替身（重启/重投语义忠实）。"""

    def __init__(self, broker: _Broker, topic: str = "topic-0", partition: int = 0):
        self.broker = broker
        self.topic = topic
        self.partition = partition
        self.seeks: list[tuple] = []

    async def getmany(self, timeout_ms=0):
        pending = [
            (offset, value)
            for offset, value in enumerate(self.broker.records)
            if offset >= self.broker.committed
        ]
        if not pending:
            raise _Done
        return {
            "tp": [
                SimpleNamespace(
                    value=value,
                    topic=self.topic,
                    partition=self.partition,
                    offset=offset,
                )
                for offset, value in pending
            ]
        }

    async def commit(self, offsets=None):
        for _tp, meta in (offsets or {}).items():
            self.broker.committed = meta.offset
            self.broker.commits.append(meta.offset)

    def seek(self, tp, offset):
        self.seeks.append((tp, offset))


def test_ten_sequential_corrupt_pdfs_are_dead_lettered_in_one_process():
    docs = [f"corrupt-{i}" for i in range(10)]
    records = [{"document_id": doc_id, "job_id": i + 1} for i, doc_id in enumerate(docs)]
    broker = _Broker(records)
    attempts: dict[int, int] = {}
    processed: list[tuple[str, int]] = []
    progress = ProgressTracker()

    async def fake_process(document_id, job_id):
        processed.append((document_id, job_id))
        return False  # 损坏 PDF：解析失败、文档已终局 FAILED

    async def fake_record(job_id):
        attempts[job_id] = attempts.get(job_id, 0) + 1
        return attempts[job_id]

    def runner() -> None:
        consumer = _ResumeConsumer(broker)
        try:
            asyncio.run(
                run_consume_loop(
                    consumer,
                    process=fake_process,
                    touch=lambda: None,
                    record_attempt=fake_record,
                    on_settled=progress.mark,
                )
            )
        except _Done:
            return  # 测试消息脚本耗尽（生产 consume 常驻轮询）

    code = supervise(runner, max_halts=5, sleep=_noop_sleep, progress=progress)

    assert code == 0, "同一进程内 10 个连续损坏 PDF 不得耗尽 MAX_CONSECUTIVE_HALTS 而退出"
    assert len(attempts) == len(docs)
    assert all(count == MAX_DELIVERY_ATTEMPTS for count in attempts.values())
    assert len(processed) == len(docs) * MAX_DELIVERY_ATTEMPTS
    assert broker.committed == len(docs)
    assert len(broker.commits) == len(docs), "每个损坏 PDF 恰好终局提交（死信）一次"
    assert progress.settled == len(docs)


@pytest.mark.asyncio
async def test_consume_wires_progress_tracker_on_committed_message(monkeypatch):
    committed: list[dict] = []
    msg = SimpleNamespace(
        value={"document_id": "doc-ok", "job_id": 1},
        topic="topic-0",
        partition=0,
        offset=0,
    )

    class _FakeKafka:
        def __init__(self, *args, **kwargs):
            self._served = False

        async def start(self):
            return None

        async def stop(self):
            return None

        async def getmany(self, timeout_ms=0):
            if not self._served:
                self._served = True
                return {"tp": [msg]}
            raise RuntimeError("stop scripted consumer")

        async def commit(self, offsets=None):
            committed.append(offsets or {})

    class _FakeProcessor:
        async def process(self, document_id, job_id, on_progress=None, parse_profile=None):
            if callable(on_progress):
                on_progress()
            return True

    async def _noop_shutdown() -> None:
        return None

    monkeypatch.setattr(consumer_mod, "AIOKafkaConsumer", _FakeKafka)
    monkeypatch.setattr(consumer_mod, "start_email_outbox_drain", lambda: None)
    monkeypatch.setattr(consumer_mod, "touch_heartbeat", lambda: None)
    monkeypatch.setattr(consumer_mod, "processor", _FakeProcessor())
    monkeypatch.setattr(consumer_mod, "shutdown_loop_resources", _noop_shutdown)

    progress = ProgressTracker()
    await consumer_mod.consume(progress=progress)

    assert progress.settled == 1, "提交成功必须记录进展，供 supervise 重置连续 halt 计数"
    assert len(committed) == 1

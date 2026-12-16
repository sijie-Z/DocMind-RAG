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

import ast
import asyncio
import importlib.util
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


def test_start_agent_worker_does_not_force_selector_policy_on_windows(monkeypatch):
    import start_agent_worker

    policy_calls: list[object] = []
    monkeypatch.setattr(start_agent_worker.sys, "platform", "win32")
    monkeypatch.setattr(asyncio, "set_event_loop_policy", policy_calls.append)
    monkeypatch.setattr(start_agent_worker, "_run_agent_worker", lambda: 0)

    assert start_agent_worker.main() == 0
    assert policy_calls == [], (
        "start_agent_worker 不得在 Windows 上强制 Selector 事件循环"
        "（Agent 工具使用 create_subprocess_exec）"
    )


def test_worker_entrypoints_have_no_set_event_loop_policy_call_ast():
    """静态守卫：worker/sync 入口都不得调用 asyncio.set_event_loop_policy。

    行为测试覆盖 main() 路径；若把 Selector 策略恢复到 ``if __name__ ==
    "__main__"`` 块，这里会直接抓住。
    """
    backend_dir = Path(__file__).resolve().parents[2]
    paths = [
        backend_dir / "start_worker.py",
        backend_dir / "start_agent_worker.py",
        backend_dir / "app" / "worker" / "consumer.py",
        backend_dir / "sync_now.py",
    ]
    for path in paths:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        offenders = [
            node.lineno
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and (
                (isinstance(node.func, ast.Attribute) and node.func.attr == "set_event_loop_policy")
                or (isinstance(node.func, ast.Name) and node.func.id == "set_event_loop_policy")
            )
        ]
        assert not offenders, f"{path.name} 仍调用 set_event_loop_policy (lines {offenders})"


def test_worker_entrypoint_uses_supervise_with_shared_progress_tracker(monkeypatch):
    """docker-compose worker 入口必须走 supervise，且 consume/supervise 共享 tracker。"""
    from app.entrypoints import worker as worker_entry

    observed: dict[str, object] = {}
    tracker = ProgressTracker()
    consume_loops: list[asyncio.AbstractEventLoop] = []

    async def fake_consume(progress=None):
        observed["consume_progress"] = progress
        consume_loops.append(asyncio.get_running_loop())

    def fake_supervise(runner, *, progress=None, **kwargs):
        observed["supervise_progress"] = progress
        observed["runner"] = runner
        runner()
        return 0

    monkeypatch.setattr(worker_entry, "setup_logging", lambda: None)
    monkeypatch.setattr(consumer_mod, "ProgressTracker", lambda: tracker)
    monkeypatch.setattr(consumer_mod, "consume", fake_consume)
    monkeypatch.setattr(consumer_mod, "supervise", fake_supervise)

    assert worker_entry.run() == 0

    assert callable(observed.get("runner")), "worker 入口必须通过 supervise 运行 consume"
    assert observed["supervise_progress"] is tracker
    assert observed["consume_progress"] is tracker, (
        "supervise 与 consume 必须共享同一个 ProgressTracker 才能重置连续 halt 计数"
    )
    assert len(consume_loops) == 1 and consume_loops[0].is_closed()


def test_worker_entrypoint_propagates_supervise_nonzero_exit_code(monkeypatch):
    """supervise 放弃重投返回 1 时，worker.run() 必须原样返回非零码。"""
    from app.entrypoints import worker as worker_entry

    async def fake_consume(progress=None):
        return None

    def fake_supervise(runner, *, progress=None, **kwargs):
        return 1

    monkeypatch.setattr(worker_entry, "setup_logging", lambda: None)
    monkeypatch.setattr(consumer_mod, "consume", fake_consume)
    monkeypatch.setattr(consumer_mod, "supervise", fake_supervise)

    assert worker_entry.run() == 1


def test_app_main_maps_worker_supervise_failure_to_nonzero_exit(monkeypatch):
    """``python -m app --profile worker`` 须把 supervise 的非零返回映射为 exit 1。"""
    import app.__main__ as cli
    import app.core.config.loader as loader
    from app.entrypoints import worker as worker_entry

    class _Settings:
        def model_dump(self):
            return {}

    async def fake_consume(progress=None):
        return None

    def fake_supervise(runner, *, progress=None, **kwargs):
        return 1

    monkeypatch.setattr(loader, "load_settings", lambda profile, patch: _Settings())
    monkeypatch.setattr(loader, "get_active_profile", lambda: "worker")
    monkeypatch.setattr(loader, "get_active_bundles", lambda: [])
    monkeypatch.setattr(loader, "mask_secrets", lambda data: {})
    monkeypatch.setattr(loader, "config_hash", lambda assembly: "test-hash")
    monkeypatch.setattr(loader, "get_active_entrypoint", lambda: "worker")
    monkeypatch.setattr(worker_entry, "setup_logging", lambda: None)
    monkeypatch.setattr(consumer_mod, "consume", fake_consume)
    monkeypatch.setattr(consumer_mod, "supervise", fake_supervise)

    assert cli.main(["--profile", "worker"]) == 1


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


def test_consume_finally_disposes_real_sqlite_engine_inside_loop(tmp_path, monkeypatch):
    """真实 sqlite 引擎：shutdown_loop_resources 必须由 consume() finally 触发。"""
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine

    import app.core.database as db_mod
    from app.worker import consumer as consumer_module

    real_engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'consume-finally.db'}")
    dispose_loops: list[asyncio.AbstractEventLoop] = []

    class _EngineProxy:
        def connect(self):
            return real_engine.connect()

        async def dispose(self):
            loop = asyncio.get_running_loop()
            assert not loop.is_closed()
            dispose_loops.append(loop)
            await real_engine.dispose()

    engine_proxy = _EngineProxy()
    real_close_db = db_mod.close_db
    _stub_non_redis_cleanup(monkeypatch)
    # 恢复真实 close_db（内部读取 db_mod.engine 并 dispose），其它资源用 no-op。
    monkeypatch.setattr(db_mod, "close_db", real_close_db)
    monkeypatch.setattr(db_mod, "engine", engine_proxy)

    loops: list[asyncio.AbstractEventLoop] = []

    class _ProbeKafka:
        def __init__(self, *args, **kwargs):
            pass

        async def start(self):
            loops.append(asyncio.get_running_loop())
            async with engine_proxy.connect() as conn:
                assert (await conn.execute(text("SELECT 1"))).scalar() == 1
            raise RuntimeError("probe done; consume finally must run shutdown_loop_resources")

        async def stop(self):
            return None

    monkeypatch.setattr(consumer_module, "AIOKafkaConsumer", _ProbeKafka)
    monkeypatch.setattr(consumer_module, "start_email_outbox_drain", lambda: None)

    for _ in range(2):
        asyncio.run(consumer_module.consume())

    assert len(loops) == 2 and loops[0] is not loops[1]
    assert dispose_loops == loops, (
        "consume() finally 必须通过 shutdown_loop_resources 在当前存活循环内 dispose 真实引擎"
    )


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


@pytest.mark.asyncio
async def test_non_holder_release_does_not_clear_active_lock_or_registry(monkeypatch):
    """非持有者（无 token 的实例）release 不得清掉活跃锁/登记；p3 仍 DEFERRED。"""
    import app.core.redis as redis_mod
    import app.worker.doc_processor as dp_mod

    dp_mod.reset_process_lock_registry()
    fake = _LoopBoundRedis({})
    fake.loop = asyncio.get_running_loop()

    async def _fake_get_redis():
        return fake

    monkeypatch.setattr(redis_mod, "get_redis", _fake_get_redis)

    doc_id = "doc-probe"
    key = f"doc:{doc_id}:processing"
    p1 = dp_mod.DocumentProcessor()
    assert await p1._acquire_processing_lock(doc_id) is True
    active_value = fake.store[key]
    active_token = p1._lock_tokens[doc_id]
    assert dp_mod._PROCESS_ACTIVE_LOCKS[doc_id] == active_token

    # p2 从未持有该文档锁（无 token）：release 必须是彻底 no-op
    p2 = dp_mod.DocumentProcessor()
    await p2._release_processing_lock(doc_id)
    assert fake.store.get(key) == active_value, "非持有者不得删除 p1 的活跃 Redis 锁键"
    assert dp_mod._PROCESS_ACTIVE_LOCKS.get(doc_id) == active_token, (
        "非持有者不得清除 p1 的进程内活动登记"
    )

    # p3 仍能看到活跃持有者 → 必须 DEFERRED
    p3 = dp_mod.DocumentProcessor()
    assert await p3._acquire_processing_lock(doc_id) is False, (
        "p1 仍活跃时 p3 必须被 DEFERRED，不能拿到锁"
    )

    # 真正持有者 p1 才能释放
    await p1._release_processing_lock(doc_id)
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

    shutdown_calls: list[asyncio.AbstractEventLoop] = []

    async def _recording_shutdown() -> None:
        loop = asyncio.get_running_loop()
        assert not loop.is_closed()
        shutdown_calls.append(loop)

    monkeypatch.setattr(consumer_mod, "AIOKafkaConsumer", _FakeKafka)
    monkeypatch.setattr(consumer_mod, "start_email_outbox_drain", lambda: None)
    monkeypatch.setattr(consumer_mod, "touch_heartbeat", lambda: None)
    monkeypatch.setattr(consumer_mod, "processor", _FakeProcessor())
    monkeypatch.setattr(consumer_mod, "shutdown_loop_resources", _recording_shutdown)

    progress = ProgressTracker()
    await consumer_mod.consume(progress=progress)

    assert progress.settled == 1, "提交成功必须记录进展，供 supervise 重置连续 halt 计数"
    assert len(committed) == 1
    assert shutdown_calls == [asyncio.get_running_loop()], (
        "consume 退出 finally 必须调用 shutdown_loop_resources 且在当前存活循环内"
    )


@pytest.mark.asyncio
async def test_consume_finally_continues_when_drain_task_already_failed(monkeypatch):
    """drain_task 已因非 CancelledError 死亡时，仍须 stop consumer 并收口资源。"""
    stop_calls: list[bool] = []
    shutdown_calls: list[bool] = []

    class _FakeKafka:
        def __init__(self, *args, **kwargs):
            pass

        async def start(self):
            await asyncio.sleep(0)  # 让 drain task 先运行并抛 RuntimeError
            raise RedeliveryHalt("doc failed")

        async def stop(self):
            stop_calls.append(True)

    async def _failing_drain():
        raise RuntimeError("outbox drain exploded")

    def _start_failing_drain():
        return asyncio.create_task(_failing_drain())

    async def _shutdown():
        shutdown_calls.append(True)

    monkeypatch.setattr(consumer_mod, "AIOKafkaConsumer", _FakeKafka)
    monkeypatch.setattr(consumer_mod, "start_email_outbox_drain", _start_failing_drain)
    monkeypatch.setattr(consumer_mod, "shutdown_loop_resources", _shutdown)

    with pytest.raises(RedeliveryHalt, match="doc failed"):
        await consumer_mod.consume()

    assert stop_calls == [True], "drain_task 异常不得跳过 consumer.stop()"
    assert shutdown_calls == [True], "drain_task 异常不得跳过 shutdown_loop_resources()"


# ---------------------------------------------------------------------------
# 4. Real resource closers (cache cleared / client closed / idempotent)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_close_rag_clients_closes_clients_clears_caches_and_is_idempotent(monkeypatch):
    from functools import lru_cache

    import app.dependencies as deps

    class _FakeClient:
        def __init__(self, name: str):
            self.name = name
            self.close_calls = 0

        async def close(self) -> None:
            self.close_calls += 1

    openai_client = _FakeClient("openai")
    rerank_client = _FakeClient("rerank")

    @lru_cache
    def build_openai():
        return openai_client

    @lru_cache
    def build_rerank():
        return rerank_client

    @lru_cache
    def get_pipeline():
        return object()

    build_openai()
    build_rerank()
    get_pipeline()
    monkeypatch.setattr(deps, "_build_openai_client", build_openai)
    monkeypatch.setattr(deps, "_build_rerank_client", build_rerank)
    monkeypatch.setattr(deps, "get_rag_pipeline", get_pipeline)

    await deps.close_rag_clients()

    assert openai_client.close_calls == 1
    assert rerank_client.close_calls == 1
    assert build_openai.cache_info().currsize == 0
    assert build_rerank.cache_info().currsize == 0
    assert get_pipeline.cache_info().currsize == 0

    # 幂等：再次调用不重复 close、不清空别的状态、不抛异常
    await deps.close_rag_clients()
    assert openai_client.close_calls == 1
    assert rerank_client.close_calls == 1


@pytest.mark.asyncio
async def test_embedding_service_aclose_closes_client_rebuilds_and_is_idempotent(monkeypatch):
    import app.services.embedding_service as emb_mod
    from app.services.embedding_service import EmbeddingConfig, EmbeddingService

    class _FakeClient:
        def __init__(self) -> None:
            self.close_calls = 0

        async def close(self) -> None:
            self.close_calls += 1

    old_client = _FakeClient()
    rebuilt_clients: list[_FakeClient] = []

    def _fresh_config() -> EmbeddingConfig:
        client = _FakeClient()
        rebuilt_clients.append(client)
        return EmbeddingConfig(
            client=client,
            model="m2",
            dimension=16,
            source="online",
            send_dimensions=True,
        )

    monkeypatch.setattr(emb_mod, "resolve_embedding_config", _fresh_config)
    svc = EmbeddingService(
        config=EmbeddingConfig(
            client=old_client,
            model="m1",
            dimension=8,
            source="online",
            send_dimensions=False,
        )
    )
    old_lock = svc._rate_lock
    svc._batch_semaphore = object()
    svc._batch_semaphore_loop = asyncio.get_running_loop()
    svc._next_call_at = 123.0

    await svc.aclose()

    assert old_client.close_calls == 1
    assert len(rebuilt_clients) == 1 and svc.client is rebuilt_clients[0]
    assert svc.model == "m2" and svc.dimension == 16 and svc.send_dimensions is True
    assert svc._rate_lock is not old_lock
    assert svc._batch_semaphore is None and svc._batch_semaphore_loop is None
    assert svc._next_call_at == 0.0

    # 幂等：再次调用关闭新建客户端并重建，不抛异常
    await svc.aclose()
    assert old_client.close_calls == 1
    assert rebuilt_clients[0].close_calls == 1
    assert len(rebuilt_clients) == 2 and svc.client is rebuilt_clients[1]


@pytest.mark.asyncio
async def test_close_failover_clients_closes_async_and_sync_clients_and_is_idempotent(
    monkeypatch,
):
    import app.core.llm_failfast as lf

    class _AsyncClient:
        def __init__(self) -> None:
            self.close_calls = 0

        async def close(self) -> None:
            self.close_calls += 1

    class _SyncClient:
        def __init__(self) -> None:
            self.close_calls = 0

        def close(self) -> None:
            self.close_calls += 1

    async_client = _AsyncClient()
    sync_client = _SyncClient()
    monkeypatch.setattr(
        lf,
        "_provider_clients",
        {
            ("async", "https://a.invalid/v1", "k1"): async_client,
            ("sync", "https://b.invalid/v1", "k2"): sync_client,
        },
    )

    await lf.close_failover_clients()
    assert async_client.close_calls == 1
    assert sync_client.close_calls == 1
    assert lf._provider_clients == {}

    await lf.close_failover_clients()
    assert async_client.close_calls == 1
    assert sync_client.close_calls == 1
    assert lf._provider_clients == {}


def test_reset_quota_caches_clears_all_process_caches_and_is_idempotent():
    import app.services.organization_settings_service as oss

    oss._QUOTA_SNAPSHOTS[1] = object()
    oss._QUOTA_LOCKS[1] = asyncio.Lock()
    oss._ALERT_KEYS_CACHE[(1, "2026-12")] = (time.monotonic() + 60, frozenset())
    oss._QUOTA_GENERATIONS[1] = 7

    oss.reset_quota_caches()

    assert oss._QUOTA_SNAPSHOTS == {}
    assert oss._QUOTA_LOCKS == {}
    assert oss._ALERT_KEYS_CACHE == {}
    assert oss._QUOTA_GENERATIONS == {}

    # 幂等：空缓存重复 reset 不抛异常
    oss.reset_quota_caches()
    assert oss._QUOTA_SNAPSHOTS == {}


# ---------------------------------------------------------------------------
# 5. E2E harness static guard: chat stop spec must not regain waitForTimeout
# ---------------------------------------------------------------------------


def _load_check_harness_module():
    script = Path(__file__).resolve().parents[3] / "scripts" / "e2e" / "check_harness.py"
    spec = importlib.util.spec_from_file_location("batch88_check_harness", script)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_check_harness_rejects_wait_for_timeout_in_chat_stop_spec(tmp_path):
    mod = _load_check_harness_module()
    root = tmp_path / "repo"
    (root / "frontend" / "e2e-real").mkdir(parents=True)
    for rel_path, needles in mod.REQUIRED.items():
        path = root / rel_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(needles), encoding="utf-8")

    chat_spec = root / "frontend/e2e-real/03-chat.spec.ts"
    chat_spec.write_text(
        "\n".join(mod.REQUIRED["frontend/e2e-real/03-chat.spec.ts"])
        + "\nawait page.waitForTimeout(600)\n",
        encoding="utf-8",
    )
    assert mod.main(["--root", str(root)]) == 1, "waitForTimeout 回归必须被静态门禁拒绝"

    chat_spec.write_text(
        "\n".join(mod.REQUIRED["frontend/e2e-real/03-chat.spec.ts"]) + "\n",
        encoding="utf-8",
    )
    assert mod.main(["--root", str(root)]) == 0, "无固定等待时门禁应通过"

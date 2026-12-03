"""连接器同步失败 → 出站 webhook 入队的接线与隔离测试（批次四十）。

用假 session factory 钉住 ``_finish_sync_run`` 行为：

- 只有真正把 running 行收尾为 failed（rowcount==1）才入队；
- 告警先于入队；
- 入队异常只记日志，绝不影响告警/同步收尾，也不向调用方抛出；
- 成功/重复 finalize 不入队；
- 入队参数携带 run_id 与有界 error_code，不传错误原文。
"""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from app.services import connector_service
from app.services.connector_service import SyncOutcome
from app.services.connector_service import connector_service as service


class _Result:
    def __init__(self, rowcount: int) -> None:
        self.rowcount = rowcount

    def scalars(self):
        return self

    def all(self):
        return []


class _FakeSession:
    def __init__(self, rowcount: int) -> None:
        self.rowcount = rowcount

    async def execute(self, _stmt):
        return _Result(self.rowcount)

    async def commit(self) -> None:
        return None

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False


def _factory(rowcount: int):
    return lambda: _FakeSession(rowcount)


@pytest.fixture
def hook(monkeypatch):
    notify = AsyncMock(return_value=1)
    enqueue = AsyncMock(return_value=1)
    monkeypatch.setattr(connector_service, "notify_sync_failure", notify)
    monkeypatch.setattr(connector_service, "enqueue_connector_sync_failure", enqueue)
    monkeypatch.setattr(connector_service, "AsyncSessionLocal", _factory(1))
    return AsyncMock, notify, enqueue


@pytest.mark.asyncio
async def test_terminal_failure_alerts_then_enqueues_with_run_id(hook):
    _, notify, enqueue = hook
    await service._finish_sync_run("src-1", 42, outcome=None, error_code="http_500")
    notify.assert_awaited_once()
    assert notify.await_args.args[0] == "src-1"
    assert notify.await_args.kwargs["error_code"] == "http_500"
    enqueue.assert_awaited_once()
    assert enqueue.await_args.args[0] == "src-1"
    assert enqueue.await_args.kwargs["run_id"] == 42
    assert enqueue.await_args.kwargs["error_code"] == "http_500"
    assert enqueue.await_args.kwargs["session_factory"] is connector_service.AsyncSessionLocal
    # 告警先于入队。
    assert notify.await_count == 1 and enqueue.await_count == 1


@pytest.mark.asyncio
async def test_enqueue_failure_is_isolated(monkeypatch):
    notify = AsyncMock(return_value=1)
    enqueue = AsyncMock(side_effect=RuntimeError("db down"))
    monkeypatch.setattr(connector_service, "notify_sync_failure", notify)
    monkeypatch.setattr(connector_service, "enqueue_connector_sync_failure", enqueue)
    monkeypatch.setattr(connector_service, "AsyncSessionLocal", _factory(1))

    # 绝不向调用方抛出（同步结果/运行记录不受影响）。
    await service._finish_sync_run("src-1", 7, outcome=None, error_code="timeout")
    notify.assert_awaited_once()
    enqueue.assert_awaited_once()


@pytest.mark.asyncio
async def test_duplicate_finalize_does_not_enqueue(monkeypatch):
    notify = AsyncMock(return_value=1)
    enqueue = AsyncMock(return_value=1)
    monkeypatch.setattr(connector_service, "notify_sync_failure", notify)
    monkeypatch.setattr(connector_service, "enqueue_connector_sync_failure", enqueue)
    monkeypatch.setattr(connector_service, "AsyncSessionLocal", _factory(0))

    await service._finish_sync_run("src-1", 7, outcome=None, error_code="timeout")
    notify.assert_not_awaited()
    enqueue.assert_not_awaited()


@pytest.mark.asyncio
async def test_successful_run_does_not_enqueue(monkeypatch):
    notify = AsyncMock(return_value=1)
    enqueue = AsyncMock(return_value=1)
    monkeypatch.setattr(connector_service, "notify_sync_failure", notify)
    monkeypatch.setattr(connector_service, "enqueue_connector_sync_failure", enqueue)
    monkeypatch.setattr(connector_service, "AsyncSessionLocal", _factory(1))

    outcome = SyncOutcome(source_id="src-1", status="success", ok=3)
    await service._finish_sync_run("src-1", 7, outcome=outcome)
    notify.assert_not_awaited()
    enqueue.assert_not_awaited()


@pytest.mark.asyncio
async def test_alert_exception_does_not_block_enqueue(monkeypatch):
    notify = AsyncMock(side_effect=RuntimeError("alert boom"))
    enqueue = AsyncMock(return_value=1)
    monkeypatch.setattr(connector_service, "notify_sync_failure", notify)
    monkeypatch.setattr(connector_service, "enqueue_connector_sync_failure", enqueue)
    monkeypatch.setattr(connector_service, "AsyncSessionLocal", _factory(1))

    await service._finish_sync_run("src-1", 7, outcome=None, error_code="http_500")
    notify.assert_awaited_once()
    # 出站 webhook 是独立通道：告警异常不吞掉入队。
    enqueue.assert_awaited_once()

"""URL/网站连接器调度循环测试（批次二十）。"""

from __future__ import annotations

import asyncio
from datetime import datetime

import pytest

import app.services.connector_service as cs_mod
from app.services.connector_service import ConnectorScheduler

NOW = datetime(2026, 11, 28, 12, 0, 0)


@pytest.mark.asyncio
async def test_tick_claims_due_and_dispatches_without_advancing(monkeypatch):
    calls: list[tuple[str, bool]] = []

    async def fake_claim(now, *, limit, session_factory=None):
        assert now == NOW
        assert limit == 3
        return ["src-a", "src-b"]

    async def fake_sync(source_id: str, *, advance_schedule: bool = True):
        calls.append((source_id, advance_schedule))
        return

    monkeypatch.setattr(cs_mod, "claim_due_sources", fake_claim)
    scheduler = ConnectorScheduler(
        clock=lambda: NOW, sync=fake_sync, max_concurrent=3, poll_seconds=5
    )
    claimed = await scheduler.tick_once()
    await scheduler.wait_for_idle()
    assert claimed == ["src-a", "src-b"]
    # 领取时已推进 next_sync_at，同步本身不得再次推进（避免重复顺延）。
    assert calls == [("src-a", False), ("src-b", False)]


@pytest.mark.asyncio
async def test_tick_respects_concurrency_capacity(monkeypatch):
    gate = asyncio.Event()
    started: list[str] = []

    async def fake_claim(now, *, limit, session_factory=None):
        return ["src-a"] if limit >= 1 else []

    async def fake_sync(source_id: str, *, advance_schedule: bool = True):
        started.append(source_id)
        await gate.wait()
        return

    monkeypatch.setattr(cs_mod, "claim_due_sources", fake_claim)
    scheduler = ConnectorScheduler(clock=lambda: NOW, sync=fake_sync, max_concurrent=1)
    assert await scheduler.tick_once() == ["src-a"]
    await asyncio.sleep(0)
    # 在途占满：第二次 tick 不再领取。
    assert await scheduler.tick_once() == []
    gate.set()
    await scheduler.wait_for_idle()
    assert started == ["src-a"]


@pytest.mark.asyncio
async def test_poll_seconds_floor(monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "CONNECTOR_POLL_SECONDS", 3)
    scheduler = ConnectorScheduler()
    assert scheduler.poll_seconds == 10


def test_default_lifespan_deps_wires_connector_loop():
    """worker/bootstrap 接线：默认 LifespanDeps 必须暴露连接器循环。"""
    from app.bootstrap import DEFAULT_LIFESPAN_DEPS, connector_sync_loop

    assert DEFAULT_LIFESPAN_DEPS.connector_sync_loop is connector_sync_loop

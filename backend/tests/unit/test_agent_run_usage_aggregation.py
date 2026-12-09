"""run 级 token/成本聚合（批次五十）——与 token_usage_records 口径一致。

覆盖：按 task_id 分组重算 total_tokens / cost_usd / primary_model /
usage_by_model；resume 多段累加幂等（重算不是二次累加）；无记录时用
ctx.usage_by_model 兜底计价；无数据不写 0；DB 故障不影响主流程（返回 False）。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import defer
from sqlalchemy.pool import StaticPool

from app.agent import checkpoint
from app.core import database as db_module
from app.core.database import Base
from app.models.agent_task import AgentTask, TaskStatus
from app.models.token_usage import TokenUsageRecord


@pytest.fixture
async def usage_db(monkeypatch):
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(db_module, "AsyncSessionLocal", factory, raising=True)
    try:
        yield factory
    finally:
        await engine.dispose()


async def _task(factory, task_id: str, **overrides) -> None:
    async with factory() as db:
        db.add(
            AgentTask(
                id=task_id,
                user_id=1,
                organization_id=1,
                query="q",
                status=TaskStatus.COMPLETED,
                **overrides,
            )
        )
        await db.commit()


def _usage(
    task_id: str,
    model: str,
    input_tokens: int,
    output_tokens: int,
    cost_usd: float,
    *,
    created_at: datetime | None = None,
) -> TokenUsageRecord:
    return TokenUsageRecord(
        user_id=1,
        organization_id=1,
        model=model,
        source="agent",
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cost_usd=cost_usd,
        task_id=task_id,
        feature="agent",
        created_at=created_at or datetime.now(UTC),
    )


@pytest.mark.asyncio
async def test_refresh_aggregates_from_token_usage_records(usage_db):
    factory = usage_db
    await _task(factory, "task-agg")
    base = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
    async with factory() as db:
        db.add_all(
            [
                _usage("task-agg", "deepseek-chat", 100, 50, 0.001, created_at=base),
                _usage(
                    "task-agg",
                    "deepseek-chat",
                    50,
                    25,
                    0.0005,
                    created_at=base + timedelta(seconds=1),
                ),
                _usage(
                    "task-agg", "other-model", 10, 5, 0.0001, created_at=base + timedelta(seconds=2)
                ),
                # 别的任务不得混入
                _usage("task-other", "deepseek-chat", 9999, 9999, 9.999),
            ]
        )
        await db.commit()

    assert await checkpoint.refresh_task_usage("task-agg") is True

    async with factory() as db:
        task = (await db.execute(select(AgentTask).where(AgentTask.id == "task-agg"))).scalar_one()
        assert task.total_tokens == 240
        assert task.cost_usd == pytest.approx(0.0016)
        assert task.primary_model == "deepseek-chat"
        assert task.usage_by_model == {
            "deepseek-chat": {"input_tokens": 150, "output_tokens": 75, "cost_usd": 0.0015},
            "other-model": {"input_tokens": 10, "output_tokens": 5, "cost_usd": 0.0001},
        }


@pytest.mark.asyncio
async def test_refresh_is_recompute_not_accumulate_across_resume_segments(usage_db):
    factory = usage_db
    await _task(factory, "task-resume")
    async with factory() as db:
        db.add(_usage("task-resume", "deepseek-chat", 100, 20, 0.001))
        await db.commit()
    assert await checkpoint.refresh_task_usage("task-resume") is True

    # 第二次 resume 段：再写一条记录后重算，总量必须包含两段但不得重复累加。
    async with factory() as db:
        db.add(_usage("task-resume", "deepseek-chat", 30, 10, 0.0002))
        await db.commit()
    assert await checkpoint.refresh_task_usage("task-resume") is True
    assert await checkpoint.refresh_task_usage("task-resume") is True

    async with factory() as db:
        task = (
            await db.execute(select(AgentTask).where(AgentTask.id == "task-resume"))
        ).scalar_one()
    assert task.total_tokens == 160
    assert task.cost_usd == pytest.approx(0.0012)


@pytest.mark.asyncio
async def test_refresh_falls_back_to_ctx_usage_when_no_records(usage_db):
    factory = usage_db
    await _task(factory, "task-fallback")

    assert (
        await checkpoint.refresh_task_usage(
            "task-fallback", fallback_usage={"deepseek-chat": (1000, 200)}
        )
        is True
    )

    from app.api.v1.endpoints.token_usage import _estimate_cost

    expected_cost = round(float(_estimate_cost("deepseek-chat", 1000, 200)), 6)
    async with factory() as db:
        task = (
            await db.execute(select(AgentTask).where(AgentTask.id == "task-fallback"))
        ).scalar_one()
    assert task.total_tokens == 1200
    assert task.cost_usd == pytest.approx(expected_cost)
    assert task.primary_model == "deepseek-chat"
    assert task.usage_by_model == {
        "deepseek-chat": {"input_tokens": 1000, "output_tokens": 200, "cost_usd": expected_cost}
    }


@pytest.mark.asyncio
async def test_refresh_without_any_usage_keeps_columns_null(usage_db):
    factory = usage_db
    await _task(factory, "task-empty")
    assert await checkpoint.refresh_task_usage("task-empty") is False
    assert await checkpoint.refresh_task_usage("task-missing") is False
    assert await checkpoint.refresh_task_usage(None) is False
    async with factory() as db:
        task = (
            await db.execute(select(AgentTask).where(AgentTask.id == "task-empty"))
        ).scalar_one()
    assert task.total_tokens is None
    assert task.cost_usd is None
    assert task.primary_model is None
    assert task.usage_by_model is None


@pytest.mark.asyncio
async def test_refresh_db_failure_is_swallowed(monkeypatch):
    class _Broken:
        def __call__(self):  # pragma: no cover - 调用即抛
            raise RuntimeError("db down")

    monkeypatch.setattr(db_module, "AsyncSessionLocal", _Broken(), raising=True)
    assert await checkpoint.refresh_task_usage("task-any") is False


@pytest.mark.asyncio
async def test_refresh_primary_model_tie_breaks_lexicographically(usage_db):
    factory = usage_db
    await _task(factory, "task-tie")
    async with factory() as db:
        db.add_all(
            [
                _usage("task-tie", "model-b", 10, 5, 0.0002),
                _usage("task-tie", "model-a", 12, 3, 0.0003),
            ]
        )
        await db.commit()
    assert await checkpoint.refresh_task_usage("task-tie") is True
    async with factory() as db:
        task = (await db.execute(select(AgentTask).where(AgentTask.id == "task-tie"))).scalar_one()
    assert task.primary_model == "model-a", "同 token 时按模型名升序稳定取第一个"
    assert task.total_tokens == 30


@pytest.mark.asyncio
async def test_refresh_ignores_corrupt_context_snapshot(usage_db):
    """毒丸快照不得阻断聚合（select defer context_snapshot/query）。"""
    from sqlalchemy import text

    factory = usage_db
    await _task(factory, "task-poison")
    async with factory() as db:
        await db.execute(
            text("UPDATE agent_tasks SET context_snapshot = '{broken' WHERE id = 'task-poison'")
        )
        db.add(_usage("task-poison", "deepseek-chat", 10, 5, 0.0002))
        await db.commit()
    assert await checkpoint.refresh_task_usage("task-poison") is True
    async with factory() as db:
        # 毒丸快照列本身仍不可读；只校验聚合列（defer 毒丸列）。
        task = (
            await db.execute(
                select(AgentTask)
                .where(AgentTask.id == "task-poison")
                .options(defer(AgentTask.context_snapshot))
            )
        ).scalar_one()
    assert task.total_tokens == 15


@pytest.mark.asyncio
async def test_record_agent_cost_records_usage_before_refreshing(monkeypatch):
    from app.agent.exec_context import ExecutionContext
    from app.agent.service import AgentService

    ctx = ExecutionContext(query="q")
    ctx.usage_by_model = {"deepseek-chat": (100, 20)}
    order: list[str] = []

    async def _noop_record(**kwargs):
        order.append("record")

    async def _refresh(*args, **kwargs):
        order.append("refresh")
        return True

    monkeypatch.setattr("app.api.v1.endpoints.token_usage.record_token_usage", _noop_record)
    monkeypatch.setattr(checkpoint, "refresh_task_usage", _refresh)

    service = AgentService()
    await service._record_agent_cost(
        ctx=ctx,
        task_id="task-wire",
        request_id="req-1",
        organization_id=1,
        user_id=1,
    )
    assert order == ["record", "refresh"], "聚合必须发生在用量记录写入之后"


@pytest.mark.asyncio
async def test_record_agent_cost_triggers_usage_aggregate(monkeypatch):
    from app.agent.exec_context import ExecutionContext
    from app.agent.service import AgentService

    ctx = ExecutionContext(query="q")
    ctx.usage_by_model = {"deepseek-chat": (100, 20)}

    async def _noop_record(**kwargs):
        return None

    refresh = AsyncMock(return_value=True)
    monkeypatch.setattr("app.api.v1.endpoints.token_usage.record_token_usage", _noop_record)
    monkeypatch.setattr(checkpoint, "refresh_task_usage", refresh)

    service = AgentService()
    await service._record_agent_cost(
        ctx=ctx,
        task_id="task-wire",
        request_id="req-1",
        organization_id=1,
        user_id=1,
    )
    refresh.assert_awaited_once()
    assert refresh.await_args.args == ("task-wire",)
    assert refresh.await_args.kwargs["fallback_usage"] == {"deepseek-chat": (100, 20)}

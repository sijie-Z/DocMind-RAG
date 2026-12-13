"""批次七十四测试公共夹具：文件型 SQLite（并行子任务需要独立连接）、假 runner。"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.models  # noqa: F401 — 注册全部 ORM 表（create_all）
from app.agent.multi_agent import ChildExecutionResult, SubagentRunSpec
from app.core.database import Base


@dataclass
class FakeRunner:
    """可编排的假子代理：记录调用、可选延迟/失败/取消。"""

    results: dict[str, ChildExecutionResult] | None = None
    delay: float = 0.0
    fail_nodes: set[str] | None = None
    fail_exc: Exception | None = None
    inflight: int = 0
    peak: int = 0
    started: list[str] | None = None
    specs: list[SubagentRunSpec] | None = None

    def __post_init__(self) -> None:
        self.results = self.results or {}
        self.fail_nodes = self.fail_nodes or set()
        self.started = self.started or []
        self.specs = self.specs or []

    async def __call__(self, spec: SubagentRunSpec) -> ChildExecutionResult:
        self.started.append(spec.child_task_id)
        self.specs.append(spec)
        self.inflight += 1
        self.peak = max(self.peak, self.inflight)
        try:
            if self.delay:
                await asyncio.sleep(self.delay)
            if spec.child_task_id in self.fail_nodes:
                raise self.fail_exc or RuntimeError(f"boom-{spec.child_task_id}")
            return self.results.get(
                spec.child_task_id,
                ChildExecutionResult(
                    summary=f"result-{spec.child_task_id}",
                    tokens_in=10,
                    tokens_out=5,
                    cost_usd=0.001,
                    latency_ms=7,
                    model="fake-model",
                ),
            )
        finally:
            self.inflight -= 1


async def make_factory(db_path):
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{db_path.as_posix()}",
        connect_args={"timeout": 30},
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    return engine, factory


async def create_org(engine, org_id: int = 1) -> None:
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from app.models.organization import Organization

    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as db:
        db.add(Organization(id=org_id, name=f"Org{org_id}", owner_id=1))
        await db.commit()


def as_dicts(result: Any) -> dict[str, dict[str, Any]]:
    return {str(item["child_task_id"]): item for item in result.children}

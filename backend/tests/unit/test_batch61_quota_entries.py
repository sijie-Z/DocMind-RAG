"""批次六十一：非 HTTP 入口的组织预算闸门（headless）。

RPC / ACP / worker / IM / 摘要 / 评委入口在各自测试文件中覆盖；本文件补
headless 入口：配额超限必须在 Agent/LLM 之前收敛为 exit 1，且不泄露用量。
"""

from datetime import UTC, datetime

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.models  # noqa: F401 — create_all 需要全部表
from app.core.database import Base
from app.models.organization import Organization
from app.models.organization_settings import OrganizationSettings
from app.models.token_usage import TokenUsageRecord


@pytest.mark.asyncio
async def test_headless_blocked_by_org_quota_before_llm(tmp_path, monkeypatch, capsys):
    from app.agent.service import agent_service
    from app.entrypoints import headless

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'headless_quota.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as db:
        db.add_all(
            [
                Organization(id=1, name="org-h", owner_id=1),
                OrganizationSettings(organization_id=1, monthly_cost_quota_usd=1),
                TokenUsageRecord(
                    user_id=1,
                    organization_id=1,
                    model="m",
                    source="rag_chat",
                    input_tokens=1,
                    output_tokens=0,
                    cost_usd=5.0,
                    created_at=datetime.now(UTC),
                ),
            ]
        )
        await db.commit()

    # _run_chat 在函数内 ``from app.core.database import AsyncSessionLocal``：
    # 改模块属性即可让入口使用 sqlite。
    import app.core.database as database_module

    monkeypatch.setattr(database_module, "AsyncSessionLocal", factory)
    calls: list[int] = []

    async def fake_chat(**_kwargs):
        calls.append(1)
        yield None  # pragma: no cover - 配额拒绝时不应进入迭代

    monkeypatch.setattr(agent_service, "chat", fake_chat)

    rc = await headless._run_chat("hi", user_id=1, org_id=1)
    captured = capsys.readouterr()
    assert rc == 1
    assert calls == [], "配额拒绝必须先于 Agent/LLM 调用"
    assert "配额" in captured.err
    assert "5" not in captured.err, "headless 错误不得回显组织用量"
    await engine.dispose()

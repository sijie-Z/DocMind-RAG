"""批次八十一 H-06：eval live 实验的 provider 用量记账与运行中配额复核。

旧实现：live 模式用服务端 LLM Key，completion token 只写 ``eval_experiment_runs``，
``token_usage_records`` 永不增长；入口只做一次月度配额检查，50 case × 2 variant
可在一次运行中持续超发。

变异点（逐条对应断言）：
- 删除 ``_record_experiment_usage`` 调用 → 用量行/记录为空，用例红；
- 删除每个 case 前的 ``ensure_monthly_quota`` 复核 → 运行不停止，用例红；
- 记账漏 org/user/source/feature → 断言红。
"""

from __future__ import annotations

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.models import Base
from app.models.eval_platform import EvalExperimentRun
from app.models.organization_settings import OrganizationSettings
from app.models.token_usage import TokenUsageRecord
from app.services import eval_platform_service as service
from app.services.organization_settings_service import reset_quota_caches


@pytest.fixture()
async def env(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{(tmp_path / 'b81eval.db').as_posix()}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    yield factory
    await engine.dispose()


@pytest.mark.asyncio
async def test_live_experiment_usage_is_recorded_and_stops_on_quota(env, monkeypatch):
    factory = env
    reset_quota_caches()
    import app.core.database as database

    # 让真实 record_token_usage 的独立 session 落到本用例的 SQLite。
    monkeypatch.setattr(database, "AsyncSessionLocal", factory)

    async with factory() as db:
        dataset = await service.create_dataset(
            db,
            organization_id=1,
            user_id=7,
            is_admin=True,
            name="h06",
            description=None,
            scope="org",
        )
    for index in range(3):
        async with factory() as db:
            await service.create_case(
                db,
                organization_id=1,
                dataset_id=dataset["id"],
                user_id=7,
                is_admin=True,
                case_key=f"c{index}",
                input_text=f"input-{index}",
                expected_output=None,
                context=None,
                metadata=None,
                tags=None,
                source="custom",
            )
    async with factory() as db:
        experiment = await service.create_experiment(
            db,
            organization_id=1,
            user_id=7,
            is_admin=True,
            name="live-quota",
            dataset_id=dataset["id"],
            config_a={"mode": "live", "model": "m", "prompt": "{input}"},
            config_b={"mode": "live", "model": "m", "prompt": "B {input}"},
        )

    # 配额很小但初始用量为 0：入口放行，第一次 case 记账后运行中复核必须硬停。
    async with factory() as db:
        db.add(OrganizationSettings(organization_id=1, monthly_token_quota=1))
        await db.commit()
    reset_quota_caches()

    async def completer(_messages, _model):
        return {
            "choices": [{"message": {"content": "answer"}}],
            "usage": {"prompt_tokens": 4, "completion_tokens": 2},
        }

    async with factory() as db:
        result = await service.run_experiment(
            db,
            organization_id=1,
            experiment_id=experiment["id"],
            user_id=7,
            is_admin=True,
            llm_completer=completer,
        )

    assert result["status"] == "failed"
    assert result["error_code"] == "ORG_TOKEN_QUOTA_EXCEEDED"
    statuses = [row["status"] for row in result["runs"]]
    assert statuses.count("budget_exceeded") == 4  # 后两个 case × 2 variant
    assert statuses.count("completed") == 2  # 第一个 case 已完成且已记账

    async with factory() as db:
        usage_rows = (await db.execute(select(TokenUsageRecord))).scalars().all()
        run_rows = (
            (
                await db.execute(
                    select(EvalExperimentRun).where(
                        EvalExperimentRun.experiment_id == experiment["id"]
                    )
                )
            )
            .scalars()
            .all()
        )
    assert len(usage_rows) == 2
    for row in usage_rows:
        assert row.organization_id == 1
        assert row.user_id == 7
        assert row.source == service.EVAL_USAGE_SOURCE
        assert row.feature == f"{service.EVAL_USAGE_FEATURE_PREFIX}{experiment['id']}"
        assert row.model == "m"
        assert (row.input_tokens, row.output_tokens) == (4, 2)
    assert len(run_rows) == 6


@pytest.mark.asyncio
async def test_live_run_token_budget_stops_remaining_cases(env, monkeypatch):
    """H-06：单次运行的 token 预算必须在运行中复核（1M 上限的可测变体）。"""
    factory = env
    reset_quota_caches()
    recorded: list[dict] = []

    async def _capture(**kwargs):
        recorded.append(kwargs)

    monkeypatch.setattr("app.api.v1.endpoints.token_usage.record_token_usage", _capture)
    monkeypatch.setattr(service, "MAX_EXPERIMENT_RUN_TOKENS", 10)

    async with factory() as db:
        dataset = await service.create_dataset(
            db,
            organization_id=1,
            user_id=7,
            is_admin=True,
            name="h06-token-cap",
            description=None,
            scope="org",
        )
    for index in range(2):
        async with factory() as db:
            await service.create_case(
                db,
                organization_id=1,
                dataset_id=dataset["id"],
                user_id=7,
                is_admin=True,
                case_key=f"t{index}",
                input_text=f"input-{index}",
                expected_output=None,
                context=None,
                metadata=None,
                tags=None,
                source="custom",
            )
    async with factory() as db:
        experiment = await service.create_experiment(
            db,
            organization_id=1,
            user_id=7,
            is_admin=True,
            name="live-token-cap",
            dataset_id=dataset["id"],
            config_a={"mode": "live", "model": "m", "prompt": "{input}"},
            config_b={"mode": "live", "model": "m", "prompt": "B {input}"},
        )

    async def completer(_messages, _model):
        return {
            "choices": [{"message": {"content": "answer"}}],
            "usage": {"prompt_tokens": 4, "completion_tokens": 2},
        }

    async with factory() as db:
        result = await service.run_experiment(
            db,
            organization_id=1,
            experiment_id=experiment["id"],
            user_id=7,
            is_admin=True,
            llm_completer=completer,
        )

    assert result["status"] == "failed"
    assert result["error_code"] == service.EXPERIMENT_TOKEN_BUDGET_ERROR
    statuses = [row["status"] for row in result["runs"]]
    assert statuses.count("completed") == 2
    assert statuses.count("budget_exceeded") == 2
    assert len(recorded) == 2

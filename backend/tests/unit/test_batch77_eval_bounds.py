"""批次七十七 P2：评测列表瘦身/keyset、A-B 运行墙钟预算、playground 进度。

覆盖：
- 用例/标注/样本列表 omit 完整正文（context/expected/payload），保留预览；
- keyset 分页（after_id / cursor）跨页不重叠、无需 OFFSET；
- A/B 运行有墙钟预算：超时后剩余行 budget_exceeded，请求有界返回；
- prompt playground 进度端点只做状态 + 分组计数。
"""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401 — 注册全部表
from app.core.config import settings
from app.core.database import Base
from app.models.eval_platform import (
    EvalAnnotation,
    EvalDataset,
    EvalDatasetCase,
    EvalExperiment,
    EvalExperimentRun,
    EvalOnlineSample,
)
from app.models.organization import Organization
from app.models.prompt_playground import PromptExperiment, PromptVariant, PromptVariantRun
from app.models.user import User
from app.services import eval_platform_service as eval_service
from app.services import prompt_playground_service as playground_service

ORG = 1
USER = 1
pytestmark = pytest.mark.asyncio


async def _factory() -> tuple:
    engine = create_async_engine(
        "sqlite+aiosqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    return engine, async_sessionmaker(engine, expire_on_commit=False)


async def _seed_org_user(s) -> None:
    s.add_all(
        [
            Organization(id=ORG, name="org", owner_id=USER),
            User(
                id=USER,
                username="u1",
                email="u1@example.com",
                hashed_password="x",
                organization_id=ORG,
                is_active=True,
            ),
        ]
    )
    await s.flush()


def _dataset(**overrides) -> EvalDataset:
    data = dict(organization_id=ORG, name="ds", scope="org", owner_key="org", created_by=USER)
    data.update(overrides)
    return EvalDataset(**data)


def _case(dataset_id: int, index: int, *, big: bool = False) -> EvalDatasetCase:
    return EvalDatasetCase(
        dataset_id=dataset_id,
        case_key=f"k{index}",
        input_text=f"input-{index}",
        expected_output=("expected-" + "x" * 2000) if big else f"expected-{index}",
        context_json={"doc": "y" * 2000} if big else {"doc": index},
        metadata_json={},
        tags=[],
        source="custom",
    )


async def test_case_list_is_lean_and_keyset_paginated():
    engine, factory = await _factory()
    try:
        async with factory() as s:
            await _seed_org_user(s)
            dataset = _dataset()
            s.add(dataset)
            await s.flush()
            for index in range(5):
                s.add(_case(dataset.id, index, big=index == 0))
            await s.commit()
            dataset_id = dataset.id
        async with factory() as s:
            first = await eval_service.list_cases(
                s,
                organization_id=ORG,
                dataset_id=dataset_id,
                user_id=USER,
                is_admin=True,
                page=1,
                page_size=2,
                view="lean",
            )
            assert len(first["items"]) == 2
            item = first["items"][0]
            assert "context" not in item and "expected_output" not in item
            assert item["has_context"] is True
            assert item["expected_output_preview"].startswith("expected-")
            assert len(item["expected_output_preview"]) <= 500
            second = await eval_service.list_cases(
                s,
                organization_id=ORG,
                dataset_id=dataset_id,
                user_id=USER,
                is_admin=True,
                page=1,
                page_size=2,
                after_id=first["next_after_id"],
                view="lean",
            )
            assert second["total"] is None
            first_ids = {row["id"] for row in first["items"]}
            second_ids = {row["id"] for row in second["items"]}
            assert first_ids.isdisjoint(second_ids)
    finally:
        await engine.dispose()


async def test_sample_list_omits_payload_and_keyset_is_stable():
    engine, factory = await _factory()
    try:
        captured = datetime(2026, 6, 1, tzinfo=UTC)
        async with factory() as s:
            await _seed_org_user(s)
            for index in range(5):
                # 前三行 captured_at 相同：keyset 必须用 (captured_at,id) 稳定排序。
                s.add(
                    EvalOnlineSample(
                        organization_id=ORG,
                        source="run",
                        sample_rate=1.0,
                        payload_hash=f"{index:064x}",
                        payload_json={"text": "z" * 20_000},
                        redaction_count=0,
                        status="pending",
                        captured_at=captured + timedelta(seconds=index // 3),
                        created_at=captured,
                    )
                )
            await s.commit()
        async with factory() as s:
            first = await eval_service.list_samples(
                s, organization_id=ORG, page=1, page_size=2, view="lean"
            )
            assert "payload" not in first["items"][0]
            assert first["items"][0]["payload_preview"].startswith("{")
            assert len(first["items"][0]["payload_preview"]) <= 500
            second = await eval_service.list_samples(
                s,
                organization_id=ORG,
                page=1,
                page_size=2,
                cursor=first["next_cursor"],
                view="lean",
            )
            assert second["total"] is None
            first_ids = {row["id"] for row in first["items"]}
            second_ids = {row["id"] for row in second["items"]}
            assert first_ids.isdisjoint(second_ids), "同 captured_at 的 keyset 页不得重叠"
    finally:
        await engine.dispose()


async def test_annotation_list_embeds_case_summary_only():
    engine, factory = await _factory()
    try:
        async with factory() as s:
            await _seed_org_user(s)
            dataset = _dataset()
            s.add(dataset)
            await s.flush()
            case = _case(dataset.id, 0, big=True)
            s.add(case)
            await s.flush()
            s.add(
                EvalAnnotation(
                    organization_id=ORG,
                    dataset_id=dataset.id,
                    case_id=case.id,
                    status="pending",
                )
            )
            await s.commit()
        async with factory() as s:
            data = await eval_service.list_annotations(
                s,
                organization_id=ORG,
                user_id=USER,
                is_admin=True,
                page=1,
                page_size=20,
                view="lean",
            )
            embedded = data["items"][0]["case"]
            assert "expected_output" not in embedded and "context" not in embedded
            assert len(embedded["input"]) <= 500
    finally:
        await engine.dispose()


async def test_full_view_preserves_legacy_body_fields():
    """默认 full view 保持旧 API 契约：context/expected/payload 原样返回。"""
    engine, factory = await _factory()
    try:
        async with factory() as s:
            await _seed_org_user(s)
            dataset = _dataset()
            s.add(dataset)
            await s.flush()
            case = _case(dataset.id, 0, big=True)
            s.add(case)
            await s.flush()
            s.add(
                EvalOnlineSample(
                    organization_id=ORG,
                    source="run",
                    sample_rate=1.0,
                    payload_hash="f" * 64,
                    payload_json={"text": "payload-body"},
                    redaction_count=0,
                    status="pending",
                    captured_at=datetime(2026, 6, 1, tzinfo=UTC),
                    created_at=datetime(2026, 6, 1, tzinfo=UTC),
                )
            )
            await s.commit()
            dataset_id, case_id = dataset.id, case.id
        async with factory() as s:
            cases = await eval_service.list_cases(
                s,
                organization_id=ORG,
                dataset_id=dataset_id,
                user_id=USER,
                is_admin=True,
                page=1,
                page_size=50,
            )
            full_item = next(item for item in cases["items"] if item["id"] == case_id)
            assert full_item["context"] == {"doc": "y" * 2000}
            assert full_item["expected_output"].startswith("expected-")
            assert cases["view"] == "full"
            samples = await eval_service.list_samples(s, organization_id=ORG, page=1, page_size=20)
            assert samples["items"][0]["payload"] == {"text": "payload-body"}
            lean_cases = await eval_service.list_cases(
                s,
                organization_id=ORG,
                dataset_id=dataset_id,
                user_id=USER,
                is_admin=True,
                page=1,
                page_size=50,
                view="lean",
            )
            lean_item = next(item for item in lean_cases["items"] if item["id"] == case_id)
            assert "context" not in lean_item and "expected_output" not in lean_item
    finally:
        await engine.dispose()


async def test_ab_experiment_run_is_time_bounded(monkeypatch):
    engine, factory = await _factory()
    try:
        async with factory() as s:
            await _seed_org_user(s)
            dataset = _dataset()
            s.add(dataset)
            await s.flush()
            cases = [_case(dataset.id, index) for index in range(3)]
            s.add_all(cases)
            await s.flush()
            experiment = EvalExperiment(
                organization_id=ORG,
                dataset_id=dataset.id,
                name="ab",
                config_a_json={"mode": "simulated", "prompt": "A"},
                config_b_json={"mode": "simulated", "prompt": "B"},
                status="draft",
                created_by=USER,
            )
            s.add(experiment)
            await s.commit()
            experiment_id = experiment.id

        async def _slow_variant(config, case, llm_completer=None):
            await asyncio.sleep(0.05)
            return {
                "output": "x",
                "latency_ms": 50,
                "tokens_in": 1,
                "tokens_out": 1,
                "cost_usd": 0.0,
                "metrics": {"has_expected": True, "exact_match": True, "contains_expected": True},
            }

        monkeypatch.setattr(eval_service, "_execute_variant", _slow_variant)
        monkeypatch.setattr(settings, "EVAL_EXPERIMENT_MAX_RUN_SECONDS", 0.01)
        started = time.perf_counter()
        async with factory() as s:
            result = await eval_service.run_experiment(
                s,
                organization_id=ORG,
                experiment_id=experiment_id,
                user_id=USER,
                is_admin=True,
            )
        elapsed = time.perf_counter() - started
        assert elapsed < 1.5, f"A/B 运行未被墙钟预算收敛：{elapsed:.2f}s"
        assert result["status"] == "failed"
        assert result["error_code"] == eval_service.EXPERIMENT_TIME_BUDGET_ERROR
        async with factory() as s:
            rows = (
                (
                    await s.execute(
                        select(EvalExperimentRun).where(
                            EvalExperimentRun.experiment_id == experiment_id
                        )
                    )
                )
                .scalars()
                .all()
            )
        assert len(rows) == 6
        exceeded = [row for row in rows if row.status == "budget_exceeded"]
        assert exceeded, "超时后未执行的行必须如实落 budget_exceeded"
    finally:
        await engine.dispose()


async def test_playground_progress_counts_without_loading_runs():
    engine, factory = await _factory()
    try:
        async with factory() as s:
            await _seed_org_user(s)
            experiment = PromptExperiment(
                id="exp-77",
                organization_id=ORG,
                name="exp",
                dataset_json={"kind": "custom", "cases": [{"case_id": "c1", "question": "q"}]},
                dataset_hash="h" * 64,
                dataset_case_count=1,
                status="running",
                created_by=USER,
            )
            s.add(experiment)
            await s.flush()
            variant = PromptVariant(
                id="var-77",
                experiment_id="exp-77",
                organization_id=ORG,
                name="v1",
                prompt_text="p",
                model="deepseek-chat",
                params={"temperature": 0.7},
                created_by=USER,
            )
            s.add(variant)
            await s.flush()
            statuses = ["completed", "completed", "running", "failed"]
            for index, status in enumerate(statuses):
                s.add(
                    PromptVariantRun(
                        id=f"run-{index}",
                        organization_id=ORG,
                        variant_id="var-77",
                        case_id=f"c{index}",
                        case_index=index,
                        status=status,
                    )
                )
            await s.commit()
        async with factory() as s:
            progress = await playground_service.experiment_progress(
                s,
                organization_id=ORG,
                experiment_id="exp-77",
                viewer_user_id=USER,
                viewer_is_admin=True,
            )
        assert progress["status"] == "running"
        assert progress["variant_count"] == 1
        assert progress["run_counts"] == {
            "total": 4,
            "running": 1,
            "completed": 2,
            "failed": 1,
        }
        assert "variants" not in progress and "runs" not in progress
    finally:
        await engine.dispose()

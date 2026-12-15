"""批次八十三 A：生产采样 hook（chat/agent/workflow/public_kb）。

判别：成功采样四来源、同一 run_ref 幂等（重复调用不新增行）、关闭/比例 0
不采样、脱敏不外泄、每日上限/保留期沿用 capture_sample、后台任务吞掉失败不
阻断用户请求、payload 有界。
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.models  # noqa: F401 — 注册全部表
from app.core.database import Base
from app.core.time_utils import utcnow
from app.models.eval_platform import EvalOnlineSample
from app.models.organization import Organization
from app.models.user import User
from app.services import eval_online_loop_service as loop_service
from app.services import eval_platform_service as eval_service

ORG = 1
USER = 7
pytestmark = pytest.mark.asyncio


async def _make_factory(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'batch83-hooks.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as db:
        db.add_all(
            [
                Organization(id=ORG, name="Org83", owner_id=USER),
                User(
                    id=USER,
                    username="u7",
                    email="u7@example.com",
                    hashed_password="x",
                    role="admin",
                    organization_id=ORG,
                    is_active=True,
                ),
            ]
        )
        await db.commit()
    return engine, factory


async def _enable(factory, *, rate=1.0, max_per_day=100, retention_days=30):
    async with factory() as db:
        await eval_service.update_sampling_settings(
            db,
            organization_id=ORG,
            user_id=USER,
            changes={
                "enabled": True,
                "sample_rate": rate,
                "max_per_day": max_per_day,
                "retention_days": retention_days,
            },
        )


async def _count_samples(factory, *, org=ORG) -> int:
    async with factory() as db:
        return int(
            (
                await db.execute(
                    select(func.count(EvalOnlineSample.id)).where(
                        EvalOnlineSample.organization_id == org
                    )
                )
            ).scalar_one()
        )


async def test_hook_samples_all_four_production_sources_idempotently(tmp_path):
    engine, factory = await _make_factory(tmp_path)
    try:
        await _enable(factory)
        for source in ("chat", "agent", "workflow", "public_kb"):
            async with factory() as db:
                result = await loop_service.record_production_sample(
                    db,
                    organization_id=ORG,
                    source=source,
                    run_ref=f"{source}:run-1",
                    source_ref="run-1",
                    payload=loop_service.sanitize_sample_payload(
                        input_text=f"{source} question",
                        answer=f"{source} answer",
                        context=[{"title": "doc", "prompt_text": "evidence"}],
                    ),
                )
            assert result["status"] == "captured", result
            assert result["sample"]["source"] == source
            assert result["sample"]["run_ref"] == f"{source}:run-1"

            # 同一 run/message 重复调用（即使 payload 不同）→ duplicate，不新增行。
            async with factory() as db:
                dup = await loop_service.record_production_sample(
                    db,
                    organization_id=ORG,
                    source=source,
                    run_ref=f"{source}:run-1",
                    source_ref="run-1",
                    payload={"input": "changed payload", "answer": "changed"},
                )
            assert dup["status"] == "duplicate"
            assert dup["reason"] == "run_ref_duplicate"
            assert dup["sample"]["id"] == result["sample"]["id"]

        assert await _count_samples(factory) == 4
    finally:
        await engine.dispose()


async def test_hook_disabled_and_rate_zero_skip_without_rows(tmp_path):
    engine, factory = await _make_factory(tmp_path)
    try:
        # 默认关闭：不采样。
        async with factory() as db:
            disabled = await loop_service.record_production_sample(
                db,
                organization_id=ORG,
                source="chat",
                run_ref="chat:disabled",
                payload={"input": "q", "answer": "a"},
            )
        assert disabled["status"] == "skipped"
        assert disabled["reason"] == "disabled"
        assert await _count_samples(factory) == 0

        # 开启但比例为 0：不采样。
        await _enable(factory, rate=0.0)
        async with factory() as db:
            zero = await loop_service.record_production_sample(
                db,
                organization_id=ORG,
                source="agent",
                run_ref="agent:rate0",
                payload={"input": "q", "answer": "a"},
            )
        assert zero["status"] == "skipped"
        assert zero["reason"] == "not_selected"
        assert await _count_samples(factory) == 0
    finally:
        await engine.dispose()


async def test_hook_redacts_payload_and_keeps_retention_and_daily_cap(tmp_path):
    engine, factory = await _make_factory(tmp_path)
    try:
        await _enable(factory, rate=1.0, max_per_day=1, retention_days=1)
        # 过期样本：采样入口沿用保留期清理 → discarded。
        async with factory() as db:
            old = EvalOnlineSample(
                organization_id=ORG,
                source="chat",
                sample_rate=1.0,
                payload_hash="old-expired",
                payload_json={"input": "old"},
                redaction_count=0,
                status="pending",
                captured_at=utcnow() - timedelta(days=10),
                created_at=utcnow() - timedelta(days=10),
            )
            db.add(old)
            await db.commit()

        payload = loop_service.sanitize_sample_payload(
            input_text="email alice@example.com phone 13800138000 api_key=sk-test-not-a-real-key",
            answer="contact bob@example.com",
            context=[{"title": f"doc-{i}", "prompt_text": "x" * 5000} for i in range(12)],
        )
        assert len(payload["context"]) == 8
        assert len(payload["context"][0]["prompt_text"]) == 4000

        async with factory() as db:
            result = await loop_service.record_production_sample(
                db,
                organization_id=ORG,
                source="public_kb",
                run_ref="public_kb:pub-1:req-1",
                source_ref="pub-1",
                payload=payload,
            )
        assert result["status"] == "captured"
        assert result["expired"] >= 1
        sample = result["sample"]
        stored = str(sample["payload"])
        assert "alice@example.com" not in stored
        assert "13800138000" not in stored
        assert "sk-test-not-a-real-key" not in stored
        assert "bob@example.com" not in stored
        assert sample["redaction_count"] >= 1

        # 每日上限（max_per_day=1）生效：第二条不同 run_ref 被跳过。
        async with factory() as db:
            capped = await loop_service.record_production_sample(
                db,
                organization_id=ORG,
                source="workflow",
                run_ref="workflow:run-2",
                payload={"input": "second", "answer": "second"},
            )
        assert capped["status"] == "skipped"
        assert capped["reason"] == "daily_cap_reached"

        async with factory() as db:
            expired = (
                await db.execute(
                    select(EvalOnlineSample).where(EvalOnlineSample.payload_hash == "old-expired")
                )
            ).scalar_one()
        assert expired.status == "discarded"
    finally:
        await engine.dispose()


async def test_hook_background_task_success_and_failure_do_not_raise(tmp_path, monkeypatch):
    engine, factory = await _make_factory(tmp_path)
    try:
        await _enable(factory)
        monkeypatch.setattr(loop_service, "AsyncSessionLocal", factory)
        judged: dict = {}

        async def _fake_judge(db, **kwargs):
            judged.update(kwargs)
            return {"status": "judged", "sample": None}

        monkeypatch.setattr(loop_service, "judge_sample", _fake_judge)

        # 无组织：不创建任务。
        assert (
            loop_service.schedule_production_sample(
                organization_id=None,
                source="chat",
                run_ref="chat:no-org",
                payload={"input": "q", "answer": "a"},
            )
            is None
        )

        task = loop_service.schedule_production_sample(
            organization_id=ORG,
            source="chat",
            run_ref="chat:bg-1",
            source_ref="msg-1",
            user_id=USER,
            payload={"input": "q", "answer": "a"},
        )
        assert task is not None
        result = await task
        assert result["status"] == "captured"
        assert judged["sample_id"] == result["sample"]["id"]
        assert judged["organization_id"] == ORG
        assert awaited_once(judged)

        # 采样异常：后台任务吞掉并返回 error 状态，调用方/用户请求无异常。
        async def _boom(*args, **kwargs):
            raise RuntimeError("db down")

        monkeypatch.setattr(eval_service, "capture_sample", _boom)
        fail_task = loop_service.schedule_production_sample(
            organization_id=ORG,
            source="agent",
            run_ref="agent:bg-fail",
            payload={"input": "q", "answer": "a"},
        )
        assert fail_task is not None
        failed = await fail_task
        assert failed["status"] == "error"
        assert failed["reason"] == "RuntimeError"
        await loop_service.drain_pending_hooks()
    finally:
        await engine.dispose()


def awaited_once(judged: dict) -> bool:
    return bool(judged.get("sample_id")) and judged.get("organization_id") == ORG

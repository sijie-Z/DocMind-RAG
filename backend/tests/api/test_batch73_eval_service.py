"""批次七十三：评测平台服务层（数据集/导入导出/标注/采样/实验）。

用文件型 SQLite（而非内存 StaticPool）：认领并发用例需要两个独立会话看到同一
数据库，且条件 UPDATE 的真实 rowcount 语义必须可验证。
"""

from __future__ import annotations

import json
from datetime import timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.time_utils import utcnow
from app.exceptions import (
    AuthorizationError,
    ConflictError,
    NotFoundError,
    QuotaExceededError,
    ValidationError,
)
from app.models import Base
from app.models.eval_platform import (
    EvalAnnotation,
    EvalDatasetCase,
    EvalExperimentRun,
    EvalOnlineSample,
)
from app.models.organization_settings import OrganizationSettings
from app.services import eval_platform_service as service


@pytest.fixture()
async def env(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{(tmp_path / 'eval73.db').as_posix()}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    yield factory
    await engine.dispose()


async def _dataset(factory, *, org=1, user=7, name="ds", scope="org", admin=True):
    async with factory() as db:
        return await service.create_dataset(
            db,
            organization_id=org,
            user_id=user,
            is_admin=admin,
            name=name,
            description="desc",
            scope=scope,
        )


async def _case(factory, dataset_id, *, key, input_text, expected=None, org=1, user=7):
    async with factory() as db:
        return await service.create_case(
            db,
            organization_id=org,
            dataset_id=dataset_id,
            user_id=user,
            is_admin=True,
            case_key=key,
            input_text=input_text,
            expected_output=expected,
            context=None,
            metadata=None,
            tags=["t"],
            source="custom",
        )


async def test_dataset_case_crud_secret_scan_and_cross_org(env):
    factory = env
    dataset = await _dataset(factory)
    assert dataset["case_count"] == 0

    async with factory() as db:
        with pytest.raises(ValidationError) as exc_info:
            await service.create_case(
                db,
                organization_id=1,
                dataset_id=dataset["id"],
                user_id=7,
                is_admin=True,
                case_key="secret",
                input_text="key sk-test-not-a-real-key",
                expected_output=None,
                context=None,
                metadata=None,
                tags=None,
                source="custom",
            )
        assert exc_info.value.error_code == service.ERROR_CASE_SECRET
        assert "sk-test-not-a-real-key" not in str(exc_info.value)

    case = await _case(factory, dataset["id"], key="k1", input_text="hello", expected="hi")
    assert case["case_key"] == "k1"

    async with factory() as db:
        with pytest.raises(ConflictError) as exc_info:
            await service.create_case(
                db,
                organization_id=1,
                dataset_id=dataset["id"],
                user_id=7,
                is_admin=True,
                case_key="k1",
                input_text="other",
                expected_output=None,
                context=None,
                metadata=None,
                tags=None,
                source="custom",
            )
        assert exc_info.value.error_code == service.ERROR_CASE_KEY_EXISTS

    # 更新时的秘密扫描同样拒绝。
    async with factory() as db:
        with pytest.raises(ValidationError):
            await service.update_case(
                db,
                organization_id=1,
                dataset_id=dataset["id"],
                case_id=case["id"],
                user_id=7,
                is_admin=True,
                expected_output="api_key=test-aws-key-not-real",
            )

    async with factory() as db:
        updated = await service.update_case(
            db,
            organization_id=1,
            dataset_id=dataset["id"],
            case_id=case["id"],
            user_id=7,
            is_admin=True,
            input="hello2",
            tags=["a", "b"],
        )
    assert updated["input"] == "hello2"
    assert updated["tags"] == ["a", "b"]

    # 跨组织 404。
    async with factory() as db:
        with pytest.raises(NotFoundError):
            await service.get_dataset(
                db,
                organization_id=2,
                dataset_id=dataset["id"],
                user_id=7,
                is_admin=True,
            )

    # 个人数据集：成员不可见，管理员可见。
    personal = await _dataset(factory, org=1, user=7, name="mine", scope="personal")
    async with factory() as db:
        listing = await service.list_datasets(db, organization_id=1, user_id=8, is_admin=False)
    assert personal["id"] not in {item["id"] for item in listing["items"]}
    async with factory() as db:
        with pytest.raises(NotFoundError):
            await service.get_dataset(
                db,
                organization_id=1,
                dataset_id=personal["id"],
                user_id=8,
                is_admin=False,
            )
    async with factory() as db:
        listing = await service.list_datasets(db, organization_id=1, user_id=8, is_admin=True)
    assert personal["id"] in {item["id"] for item in listing["items"]}

    # 从 golden/badcase/online 导入同样要求创建者或组织管理员，不能只凭读权限。
    async with factory() as db:
        with pytest.raises(AuthorizationError):
            await service.add_cases_from_source(
                db,
                organization_id=1,
                dataset_id=dataset["id"],
                user_id=8,
                is_admin=False,
                source="golden",
                source_ids=None,
                limit=1,
            )


async def test_import_export_formats_and_export_secret_guard(env):
    factory = env
    dataset = await _dataset(factory, name="import")

    payload = [
        {"case_key": "a", "input": "q-a", "expected_output": "e-a", "tags": ["x"]},
        {"case_key": "a", "input": "dup", "expected_output": None},
        {"input": "auto-key", "context": {"doc": 1}},
        {"input": "bad-secret", "expected_output": "sk-test-not-a-real-key"},
    ]
    async with factory() as db:
        stats = await service.import_cases(
            db,
            organization_id=1,
            dataset_id=dataset["id"],
            user_id=7,
            is_admin=True,
            fmt="json",
            content=json.dumps(payload),
            source="custom",
        )
    assert stats["imported"] == 2  # a + auto-key（含秘密的一条被拒绝）
    assert stats["skipped"] == 1
    assert stats["failed"] == 1

    csv_content = (
        "﻿case_key,input,expected_output,context,metadata,tags,source\n"
        'c1,"q,csv",e1,"{""k"":1}","{""m"":2}","tag1|tag2",custom\n'
    )
    async with factory() as db:
        stats = await service.import_cases(
            db,
            organization_id=1,
            dataset_id=dataset["id"],
            user_id=7,
            is_admin=True,
            fmt="csv",
            content=csv_content,
            source="custom",
        )
    assert stats["imported"] == 1
    async with factory() as db:
        listing = await service.list_cases(
            db,
            organization_id=1,
            dataset_id=dataset["id"],
            user_id=7,
            is_admin=True,
        )
    by_key = {item["case_key"]: item for item in listing["items"]}
    assert by_key["c1"]["input"] == "q,csv"
    assert by_key["c1"]["tags"] == ["tag1", "tag2"]
    assert by_key["c1"]["context"] == {"k": 1}

    # 绕过 API 直接写一条含秘密的历史行，导出必须兜底脱敏。
    async with factory() as db:
        db.add(
            EvalDatasetCase(
                dataset_id=dataset["id"],
                case_key="leak",
                input_text="token sk-test-not-a-real-key",
                expected_output="api_key=test-aws-key-not-real",
                source="custom",
                created_at=utcnow(),
            )
        )
        await db.commit()

    async with factory() as db:
        _name, exported = await service.export_dataset(
            db,
            organization_id=1,
            dataset_id=dataset["id"],
            user_id=7,
            is_admin=True,
            fmt="json",
        )
    assert "sk-test-not-a-real-key" not in exported
    assert "test-aws-key-not-real" not in exported
    assert "[SECRET_REDACTED]" in exported
    async with factory() as db:
        _name, csv_export = await service.export_dataset(
            db,
            organization_id=1,
            dataset_id=dataset["id"],
            user_id=7,
            is_admin=True,
            fmt="csv",
        )
    assert "sk-test-not-a-real-key" not in csv_export


async def test_annotation_queue_claim_complete_skip_and_duplicate_guard(env):
    factory = env
    dataset = await _dataset(factory, name="queue")
    for index in range(3):
        await _case(factory, dataset["id"], key=f"q{index}", input_text=f"question {index}")

    async with factory() as db:
        enqueued = await service.enqueue_dataset_cases(
            db,
            organization_id=1,
            dataset_id=dataset["id"],
            user_id=7,
            is_admin=True,
        )
    assert enqueued["created"] == 3
    async with factory() as db:
        again = await service.enqueue_dataset_cases(
            db,
            organization_id=1,
            dataset_id=dataset["id"],
            user_id=7,
            is_admin=True,
        )
    assert again["created"] == 0

    async with factory() as db:
        claimed = await service.claim_annotations(
            db, organization_id=1, user_id=11, dataset_id=dataset["id"], limit=2
        )
    assert len(claimed) == 2
    assert {item["annotator_id"] for item in claimed} == {11}

    async with factory() as db:
        rest = await service.claim_annotations(
            db, organization_id=1, user_id=12, dataset_id=dataset["id"], limit=10
        )
    assert len(rest) == 1
    assert rest[0]["annotator_id"] == 12

    # 并发认领：两个会话都先把同一条候选拿在手里；条件 UPDATE 只有一个赢。
    await _case(factory, dataset["id"], key="stale", input_text="stale question")
    async with factory() as db:
        await service.enqueue_dataset_cases(
            db,
            organization_id=1,
            dataset_id=dataset["id"],
            user_id=7,
            is_admin=True,
        )
    async with factory() as db:
        target = (
            (
                await db.execute(
                    select(EvalAnnotation.id)
                    .where(EvalAnnotation.case_id.is_not(None))
                    .order_by(EvalAnnotation.id.desc())
                )
            )
            .scalars()
            .first()
        )
    async with factory() as first, factory() as second:
        assert await service.claim_one(first, organization_id=1, user_id=21, annotation_id=target)
        assert not await service.claim_one(
            second, organization_id=1, user_id=22, annotation_id=target
        )

    async with factory() as db:
        stats = await service.annotation_stats(
            db, organization_id=1, user_id=11, is_admin=False, dataset_id=dataset["id"]
        )
    assert stats["total"] == 2  # 成员 11 只看未认领 + 自己的
    assert stats["claimed"] == 2

    async with factory() as db:
        # 非认领者看不到别人已认领的 pending 项：按不可见返回 404（不泄露存在性）。
        with pytest.raises(NotFoundError):
            await service.complete_annotation(
                db,
                organization_id=1,
                annotation_id=claimed[0]["id"],
                user_id=12,
                is_admin=False,
                label="bad",
                score=3,
                notes=None,
            )
    async with factory() as db:
        done = await service.complete_annotation(
            db,
            organization_id=1,
            annotation_id=claimed[0]["id"],
            user_id=11,
            is_admin=False,
            label="good",
            score=5,
            notes="ok",
        )
    assert done["status"] == "done" and done["score"] == 5
    async with factory() as db:
        skipped = await service.skip_annotation(
            db,
            organization_id=1,
            annotation_id=claimed[1]["id"],
            user_id=11,
            is_admin=False,
            notes="not applicable",
        )
    assert skipped["status"] == "skip"

    # 跨组织不可见。
    async with factory() as db:
        with pytest.raises(NotFoundError):
            await service.complete_annotation(
                db,
                organization_id=2,
                annotation_id=claimed[1]["id"],
                user_id=11,
                is_admin=True,
                label="x",
                score=None,
                notes=None,
            )


async def test_sampling_rate_redaction_caps_retention_and_promotion(env):
    factory = env
    async with factory() as db:
        defaults = await service.get_sampling_settings(db, organization_id=1)
    assert defaults["enabled"] is False

    # 采样关闭时仍执行保留期：旧 pending 样本在下一次入口即标记 discarded。
    async with factory() as db:
        db.add(
            EvalOnlineSample(
                organization_id=1,
                source="run",
                sample_rate=1.0,
                payload_hash="old-disabled",
                payload_json={"input": "old disabled"},
                redaction_count=0,
                status="pending",
                captured_at=utcnow() - timedelta(days=60),
                created_at=utcnow() - timedelta(days=60),
            )
        )
        await db.commit()

    secret_payload = {
        "input": "contact me at alice@example.com or 13800138000",
        "api_key": "sk-test-not-a-real-key",
        "contact_number": 13800138000,
        "identity": 110101199001011234,
        "nested": {"password": "hunter2", "note": "Bearer test-not-a-real-token"},
    }
    async with factory() as db:
        skipped = await service.capture_sample(
            db,
            organization_id=1,
            source="run",
            source_ref="r1",
            payload=secret_payload,
            force=False,
        )
    assert skipped["status"] == "skipped" and skipped["reason"] == "disabled"
    assert skipped["expired"] >= 1
    async with factory() as db:
        old_disabled = (
            await db.execute(
                select(EvalOnlineSample).where(EvalOnlineSample.payload_hash == "old-disabled")
            )
        ).scalar_one()
    assert old_disabled.status == "discarded"

    async with factory() as db:
        forced = await service.capture_sample(
            db,
            organization_id=1,
            source="run",
            source_ref="r1",
            payload=secret_payload,
            force=True,
        )
    assert forced["status"] == "captured"
    sample = forced["sample"]
    stored = json.dumps(sample["payload"], ensure_ascii=False)
    assert "alice@example.com" not in stored
    assert "13800138000" not in stored
    assert "hunter2" not in stored
    assert "sk-test-not-a-real-key" not in stored
    assert "test-not-a-real-token" not in stored
    assert "110101199001011234" not in stored
    assert "[SECRET_REDACTED]" in stored
    assert sample["redaction_count"] >= 5

    # 去重：同 payload 再采一次返回 duplicate，不新增行。
    async with factory() as db:
        duplicate = await service.capture_sample(
            db,
            organization_id=1,
            source="run",
            source_ref="r1",
            payload=secret_payload,
            force=True,
        )
    assert duplicate["status"] == "duplicate"

    # 开关 + 比例 1.0 + 每日上限 2。
    async with factory() as db:
        await service.update_sampling_settings(
            db,
            organization_id=1,
            user_id=7,
            changes={
                "enabled": True,
                "sample_rate": 1.0,
                "max_per_day": 3,
                "retention_days": 30,
                "condition": {"sources": ["run"], "min_chars": 1},
            },
        )
    statuses = []
    for index in range(2):
        async with factory() as db:
            result = await service.capture_sample(
                db,
                organization_id=1,
                source="run",
                payload={"input": f"sample {index}"},
                force=False,
            )
        statuses.append(result["status"])
    assert statuses == ["captured", "captured"]
    async with factory() as db:
        capped = await service.capture_sample(
            db, organization_id=1, source="run", payload={"input": "over cap"}
        )
    assert capped["status"] == "skipped" and capped["reason"] == "daily_cap_reached"

    # 条件不匹配（condition.sources 只允许 run）。
    async with factory() as db:
        filtered = await service.capture_sample(
            db, organization_id=1, source="chat", payload={"input": "chat msg"}
        )
    assert filtered["status"] == "skipped" and filtered["reason"] == "condition_not_matched"

    # 设定级 source 过滤。
    async with factory() as db:
        await service.update_sampling_settings(
            db, organization_id=1, user_id=7, changes={"source": "run"}
        )
    async with factory() as db:
        source_filtered = await service.capture_sample(
            db, organization_id=1, source="chat", payload={"input": "chat msg 2"}
        )
    assert source_filtered["status"] == "skipped"
    assert source_filtered["reason"] == "source_filtered"

    # 比例 0：不再选中，但保留期仍要执行。
    async with factory() as db:
        await service.update_sampling_settings(
            db,
            organization_id=1,
            user_id=7,
            changes={"sample_rate": 0.0, "max_per_day": 100, "source": "any"},
        )
    async with factory() as db:
        db.add(
            EvalOnlineSample(
                organization_id=1,
                source="run",
                sample_rate=1.0,
                payload_hash="old-rate0",
                payload_json={"input": "old rate0"},
                redaction_count=0,
                status="pending",
                captured_at=utcnow() - timedelta(days=60),
                created_at=utcnow() - timedelta(days=60),
            )
        )
        await db.commit()
    async with factory() as db:
        not_selected = await service.capture_sample(
            db, organization_id=1, source="run", payload={"input": "never"}
        )
    assert not_selected["status"] == "skipped" and not_selected["reason"] == "not_selected"
    assert not_selected["expired"] >= 1
    async with factory() as db:
        old = (
            await db.execute(
                select(EvalOnlineSample).where(EvalOnlineSample.payload_hash == "old-rate0")
            )
        ).scalar_one()
        discarded_id = old.id
    assert old.status == "discarded"

    # 推进到数据集 + 自动建标注队列项。
    dataset = await _dataset(factory, name="from-samples")
    async with factory() as db:
        pending = await service.list_samples(db, organization_id=1, status="pending")
    sample_ids = [item["id"] for item in pending["items"]][:2]
    async with factory() as db:
        promoted = await service.promote_samples(
            db,
            organization_id=1,
            dataset_id=dataset["id"],
            sample_ids=[*sample_ids, discarded_id],
            user_id=7,
            is_admin=True,
        )
    assert promoted["promoted"] == len(sample_ids)
    assert promoted["annotations_created"] == len(sample_ids)
    assert promoted["skipped"] >= 1
    async with factory() as db:
        discarded = await db.get(EvalOnlineSample, discarded_id)
    assert discarded.status == "discarded"
    assert discarded.dataset_case_id is None
    async with factory() as db:
        cases = await service.list_cases(
            db,
            organization_id=1,
            dataset_id=dataset["id"],
            user_id=7,
            is_admin=True,
        )
    assert {item["source"] for item in cases["items"]} == {"online"}
    assert f"online:{discarded_id}" not in {item["case_key"] for item in cases["items"]}


async def test_experiment_metrics_cost_failure_isolation_and_budget(env, monkeypatch):
    factory = env
    # 批次八十一 H-06：live 实验的 provider 用量必须按 org/user/experiment
    # 入账；测试用独立 capture 代替真实 DB session。
    recorded_usage: list[dict] = []

    async def _capture_usage(**kwargs):
        recorded_usage.append(kwargs)

    monkeypatch.setattr("app.api.v1.endpoints.token_usage.record_token_usage", _capture_usage)

    async with factory() as db:
        dataset = await service.create_dataset(
            db,
            organization_id=1,
            user_id=7,
            is_admin=True,
            name="ab",
            description=None,
            scope="org",
        )
    for index, expected in enumerate(("alpha", "beta", "gamma")):
        await _case(
            factory,
            dataset["id"],
            key=f"e{index}",
            input_text=f"input-{index}",
            expected=expected,
        )

    async with factory() as db:
        experiment = await service.create_experiment(
            db,
            organization_id=1,
            user_id=7,
            is_admin=True,
            name="exp-1",
            dataset_id=dataset["id"],
            config_a={
                "retriever": "vector",
                "rerank": False,
                "prompt": "A:{input}",
                "model": "model-a",
                "mode": "simulated",
                "price_per_1k_input": 1.0,
                "price_per_1k_output": 2.0,
            },
            config_b={
                "retriever": "hybrid",
                "rerank": True,
                "prompt": "B:{input}",
                "model": "model-b",
                "mode": "simulated",
                "price_per_1k_input": 0.5,
                "price_per_1k_output": 1.0,
            },
        )
    async with factory() as db:
        result = await service.run_experiment(
            db,
            organization_id=1,
            experiment_id=experiment["id"],
            user_id=7,
            is_admin=True,
        )
    assert result["status"] == "completed"
    assert len(result["runs"]) == 6
    comparison = result["comparison"]
    assert comparison["significance"]["evaluated"] is False
    assert comparison["variants"]["a"]["exact_match_rate"] == 1.0
    assert comparison["variants"]["a"]["total_cost_usd"] > 0
    assert comparison["variants"]["a"]["total_tokens_in"] > 0
    assert "disclaimer" in comparison

    async with factory() as db:
        compared = await service.compare_experiment(
            db,
            organization_id=1,
            experiment_id=experiment["id"],
            user_id=7,
            is_admin=True,
        )
    assert compared["no_statistical_claims"] is True
    assert compared["comparison"]["delta_a_minus_b"]["exact_match_rate"] == 0.0

    # 删除被实验引用的用例必须 409，不能留下孤儿运行行。
    async with factory() as db:
        case_list = await service.list_cases(
            db,
            organization_id=1,
            dataset_id=dataset["id"],
            user_id=7,
            is_admin=True,
        )
        target_case_id = case_list["items"][0]["id"]
        with pytest.raises(ConflictError) as exc_info:
            await service.delete_case(
                db,
                organization_id=1,
                dataset_id=dataset["id"],
                case_id=target_case_id,
                user_id=7,
                is_admin=True,
            )
        assert exc_info.value.error_code == service.ERROR_CASE_IN_USE
    async with factory() as db:
        orphan_check = (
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
    assert len(orphan_check) == 6

    # 失败隔离：live 调用器只让 input-1 抛错，其余完成；实验不得整体失败。
    async with factory() as db:
        live = await service.create_experiment(
            db,
            organization_id=1,
            user_id=7,
            is_admin=True,
            name="exp-live",
            dataset_id=dataset["id"],
            config_a={"mode": "live", "model": "m", "prompt": "{input}"},
            config_b={"mode": "live", "model": "m", "prompt": "B {input}", "rerank": True},
        )

    async def completer(messages, model):
        user_text = messages[-1]["content"]
        if "input-1" in user_text:
            raise RuntimeError("provider exploded")
        return {
            "choices": [{"message": {"content": "alpha"}}],
            "usage": {"prompt_tokens": 4, "completion_tokens": 2},
        }

    async with factory() as db:
        live_result = await service.run_experiment(
            db,
            organization_id=1,
            experiment_id=live["id"],
            user_id=7,
            is_admin=True,
            llm_completer=completer,
        )
    assert live_result["status"] == "completed"
    failed = [row for row in live_result["runs"] if row["status"] == "failed"]
    completed = [row for row in live_result["runs"] if row["status"] == "completed"]
    assert len(failed) == 2  # 变体 A/B 各一条
    assert len(completed) == 4
    assert all(row["error_code"] == service.ERROR_RUNNER for row in failed)
    # H-06：4 次成功 completion 各记一次 usage（失败调用无 provider usage）。
    assert len(recorded_usage) == 4
    for record in recorded_usage:
        assert record["organization_id"] == 1
        assert record["user_id"] == 7
        assert record["source"] == service.EVAL_USAGE_SOURCE
        assert record["feature"] == f"{service.EVAL_USAGE_FEATURE_PREFIX}{live['id']}"
        assert record["model"] == "m"
        assert (record["input_tokens"], record["output_tokens"]) == (4, 2)

    # 预算闸门：quota=0 时 429 语义（QuotaExceededError），且实验不进入 running。
    async with factory() as db:
        db.add(
            OrganizationSettings(
                organization_id=1,
                monthly_token_quota=0,
                monthly_cost_quota_usd=None,
            )
        )
        await db.commit()
    from app.services.organization_settings_service import (
        invalidate_quota_cache,
        invalidate_quota_snapshot,
    )

    invalidate_quota_cache()
    invalidate_quota_snapshot(1)
    async with factory() as db:
        with pytest.raises(QuotaExceededError):
            await service.run_experiment(
                db,
                organization_id=1,
                experiment_id=experiment["id"],
                user_id=7,
                is_admin=True,
            )
    async with factory() as db:
        row = await service.get_experiment(
            db,
            organization_id=1,
            experiment_id=experiment["id"],
            user_id=7,
            is_admin=True,
        )
    assert row.status == "completed"  # 预检失败不破坏既有完成状态

    # 另一个成员读不到别人的实验（404），管理员可以。
    async with factory() as db:
        with pytest.raises(NotFoundError):
            await service.get_experiment(
                db,
                organization_id=1,
                experiment_id=experiment["id"],
                user_id=9,
                is_admin=False,
            )


async def test_experiment_retriever_and_rerank_change_context(env):
    """retriever/rerank 不是 UI 装饰：none 清空上下文，keyword+rerank 重排。"""
    factory = env
    dataset = await _dataset(factory, name="retrieval-wiring")
    async with factory() as db:
        await service.create_case(
            db,
            organization_id=1,
            dataset_id=dataset["id"],
            user_id=7,
            is_admin=True,
            case_key="ctx",
            input_text="alpha beta",
            expected_output=None,
            context=["gamma unrelated", "alpha", "alpha beta"],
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
            name="retrieval-exp",
            dataset_id=dataset["id"],
            config_a={
                "retriever": "none",
                "rerank": False,
                "prompt": "CTX:{context}",
                "model": "m",
                "mode": "simulated",
            },
            config_b={
                "retriever": "keyword",
                "rerank": True,
                "prompt": "CTX:{context}",
                "model": "m",
                "mode": "simulated",
            },
        )
    async with factory() as db:
        result = await service.run_experiment(
            db,
            organization_id=1,
            experiment_id=experiment["id"],
            user_id=7,
            is_admin=True,
        )
    by_variant = {row["variant"]: row for row in result["runs"]}
    assert by_variant["a"]["metrics"]["retriever"] == "none"
    assert by_variant["a"]["metrics"]["context_items"] == 0
    assert by_variant["a"]["metrics"]["context_order"] == []
    assert by_variant["b"]["metrics"]["retriever"] == "keyword"
    assert by_variant["b"]["metrics"]["rerank"] is True
    assert by_variant["b"]["metrics"]["context_items"] == 2
    assert by_variant["b"]["metrics"]["context_order"] == [2, 1]
    assert by_variant["b"]["tokens_in"] > by_variant["a"]["tokens_in"]

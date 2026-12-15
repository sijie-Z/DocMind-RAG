"""批次八十三 B：在线样本自动评委。

判别：成功评分记录 score/annotator=auto/model/cost + usage；评委失败/契约违规
绝不伪造分数（judged_score/score_json 为 NULL）；预算 429 跳过且不调用评委；
人工评分与自动评分并存互不覆盖；已评幂等、缺输入/答案如实失败。
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.models  # noqa: F401 — 注册全部表
from app.core.database import Base
from app.exceptions import NotFoundError, QuotaExceededError
from app.models.eval_platform import (
    EvalAnnotation,
    EvalOnlineSample,
)
from app.models.organization import Organization
from app.models.organization_settings import OrganizationSettings
from app.models.user import User
from app.models.user_settings import UserSettings
from app.rag.errors import EvalJudgeContractError, EvalJudgeUnavailableError
from app.services import eval_online_loop_service as loop_service
from app.services import eval_platform_service as eval_service

ORG = 1
USER = 7
pytestmark = pytest.mark.asyncio


async def _make_factory(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'batch83-judge.db'}")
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


async def _seed_sample(
    factory, *, ref: str, payload: dict, status: str = "pending", source: str = "chat"
) -> int:
    async with factory() as db:
        row = EvalOnlineSample(
            organization_id=ORG,
            source=source,
            run_ref=ref,
            source_ref=ref,
            sample_rate=1.0,
            payload_hash=f"hash-{ref}",
            payload_json=payload,
            redaction_count=0,
            status=status,
        )
        db.add(row)
        await db.commit()
        await db.refresh(row)
        return int(row.id)


class _FakeEvaluator:
    def __init__(self, *, result=None, exc=None, usage=None, model: str = "fake-judge"):
        self._result = result
        self._exc = exc
        self.usage_by_model = usage or {}
        self.model = model
        self.calls: list[dict] = []

    async def evaluate(self, *, question, answer, context):
        self.calls.append({"question": question, "answer": answer, "context": context})
        if self._exc is not None:
            raise self._exc
        return self._result


async def test_judge_success_records_auto_fields_cost_and_usage(tmp_path, monkeypatch):
    engine, factory = await _make_factory(tmp_path)
    recorded: list[dict] = []

    async def _record(**kwargs):
        recorded.append(kwargs)

    alert_checks: list[dict] = []

    async def _alert_check(_db, **kwargs):
        alert_checks.append(kwargs)

    monkeypatch.setattr(loop_service, "record_token_usage", _record)
    monkeypatch.setattr(loop_service, "evaluate_regression_alert", _alert_check)
    try:
        sample_id = await _seed_sample(
            factory,
            ref="chat:ok-1",
            payload={
                "input": "合同第3条是什么？",
                "answer": "第3条规定了数据删除。",
                "context": [{"title": "办法", "prompt_text": "第3条 …"}],
            },
        )
        fake = _FakeEvaluator(
            result=SimpleNamespace(
                faithfulness=0.8, relevancy=0.9, context_precision=0.7, details={}
            ),
            usage={"fake-judge": (1000, 200)},
        )
        async with factory() as db:
            out = await loop_service.judge_sample(
                db,
                organization_id=ORG,
                sample_id=sample_id,
                evaluator=fake,
                user_id=USER,
            )
        assert out["status"] == "judged"
        sample = out["sample"]
        assert sample["judge_status"] == "judged"
        assert sample["judge_annotator"] == "auto"
        assert sample["judge_model"] == "fake-judge"
        assert sample["judge_error"] is None
        assert sample["judged_score"] == pytest.approx(0.8)
        assert sample["score_json"]["faithfulness"] == 0.8
        assert sample["score_json"]["relevancy"] == 0.9
        assert sample["score_json"]["context_precision"] == 0.7
        assert sample["score_json"]["composite"] == pytest.approx(0.8)
        assert sample["score_json"]["prompt_version"]
        assert sample["judge_cost_usd"] > 0
        assert sample["judged_at"] is not None
        assert fake.calls and fake.calls[0]["question"] == "合同第3条是什么？"
        assert fake.calls[0]["answer"] == "第3条规定了数据删除。"
        assert len(recorded) == 1
        assert recorded[0]["source"] == "eval_online_judge"
        assert recorded[0]["feature"] == f"eval_online_judge:{sample_id}"
        assert recorded[0]["input_tokens"] == 1000
        assert recorded[0]["output_tokens"] == 200
        assert recorded[0]["user_id"] == USER
        # 自动评委成功后旁路检查回归告警（删除该调用 → 本断言 RED）。
        assert alert_checks == [{"organization_id": ORG}]
    finally:
        await engine.dispose()


async def test_judge_failures_never_fake_score(tmp_path, monkeypatch):
    engine, factory = await _make_factory(tmp_path)
    try:
        payload = {"input": "q", "answer": "a", "context": []}
        unavailable_id = await _seed_sample(factory, ref="chat:fail-1", payload=payload)
        contract_exc_id = await _seed_sample(factory, ref="chat:fail-2", payload=payload)
        contract_range_id = await _seed_sample(factory, ref="chat:fail-3", payload=payload)

        async with factory() as db:
            first = await loop_service.judge_sample(
                db,
                organization_id=ORG,
                sample_id=unavailable_id,
                evaluator=_FakeEvaluator(exc=EvalJudgeUnavailableError("judge down")),
                user_id=USER,
            )
        assert first["status"] == "failed"
        s1 = first["sample"]
        assert s1["judge_status"] == "failed"
        assert s1["judge_error"] == "JUDGE_UNAVAILABLE"
        assert s1["judged_score"] is None
        assert s1["score_json"] is None
        assert s1["judge_cost_usd"] is None

        async with factory() as db:
            second = await loop_service.judge_sample(
                db,
                organization_id=ORG,
                sample_id=contract_exc_id,
                evaluator=_FakeEvaluator(exc=EvalJudgeContractError("no score")),
                user_id=USER,
            )
        assert second["status"] == "failed"
        assert second["sample"]["judge_error"] == "JUDGE_CONTRACT_VIOLATION"
        assert second["sample"]["judged_score"] is None
        assert second["sample"]["score_json"] is None

        async with factory() as db:
            third = await loop_service.judge_sample(
                db,
                organization_id=ORG,
                sample_id=contract_range_id,
                evaluator=_FakeEvaluator(
                    result=SimpleNamespace(
                        faithfulness=1.5, relevancy=0.5, context_precision=0.5, details={}
                    )
                ),
                user_id=USER,
            )
        assert third["status"] == "failed"
        assert third["sample"]["judge_error"] == "JUDGE_CONTRACT_VIOLATION"
        assert third["sample"]["judged_score"] is None
        assert third["sample"]["score_json"] is None
    finally:
        await engine.dispose()


async def test_judge_budget_429_skips_without_calling_evaluator(tmp_path, monkeypatch):
    engine, factory = await _make_factory(tmp_path)
    try:
        sample_id = await _seed_sample(
            factory, ref="chat:budget", payload={"input": "q", "answer": "a", "context": []}
        )

        async def _deny(*args, **kwargs):
            raise QuotaExceededError(
                detail={"used": 100, "quota": 100, "reset_at": "2027-01-01T00:00:00"}
            )

        monkeypatch.setattr(
            loop_service.organization_settings_service, "ensure_monthly_quota", _deny
        )
        evaluator_calls: list[int] = []

        class _FakeRAGEvaluator:
            def __init__(self, **kwargs):
                self.usage_by_model = {}

            async def evaluate(self, **kwargs):
                evaluator_calls.append(1)
                return SimpleNamespace(
                    faithfulness=0.9, relevancy=0.9, context_precision=0.9, details={}
                )

        async def _resolve(db, user=None, *, user_id=None):
            return SimpleNamespace(client=object(), model="would-call-llm")

        monkeypatch.setattr("app.services.llm_settings_service.resolve_for_user", _resolve)
        monkeypatch.setattr(loop_service.rag_evaluator, "RAGEvaluator", _FakeRAGEvaluator)

        async with factory() as db:
            out = await loop_service.judge_sample(
                db,
                organization_id=ORG,
                sample_id=sample_id,
                evaluator=None,  # 生产路径：必须过组织预算闸门
                user_id=USER,
            )
        assert out["status"] == "skipped_budget"
        sample = out["sample"]
        assert sample["judge_status"] == "skipped_budget"
        assert sample["judge_error"] == "ORG_TOKEN_QUOTA_EXCEEDED"
        assert sample["judged_score"] is None
        assert sample["score_json"] is None
        assert evaluator_calls == [], "预算 429 后不得继续调用评委"
    finally:
        await engine.dispose()


async def test_judge_and_manual_annotation_coexist_without_overwriting(tmp_path):
    engine, factory = await _make_factory(tmp_path)
    try:
        success = _FakeEvaluator(
            result=SimpleNamespace(
                faithfulness=0.8, relevancy=0.9, context_precision=0.7, details={}
            ),
            model="fake-judge",
        )
        sample_a = await _seed_sample(
            factory, ref="chat:manual-first", payload={"input": "qa", "answer": "aa"}
        )
        sample_b = await _seed_sample(
            factory, ref="chat:auto-first", payload={"input": "qb", "answer": "ab"}
        )

        # 建数据集/用例/标注（sample_a 人工先评，sample_b 自动先评）。
        async with factory() as db:
            dataset = await eval_service.create_dataset(
                db,
                organization_id=ORG,
                user_id=USER,
                is_admin=True,
                name="coexist",
                description=None,
                scope="org",
            )
            case_a = await eval_service.create_case(
                db,
                organization_id=ORG,
                dataset_id=dataset["id"],
                user_id=USER,
                is_admin=True,
                case_key="online:a",
                input_text="qa",
                expected_output=None,
                context=None,
                metadata=None,
                tags=["online"],
                source="online",
            )
            case_b = await eval_service.create_case(
                db,
                organization_id=ORG,
                dataset_id=dataset["id"],
                user_id=USER,
                is_admin=True,
                case_key="online:b",
                input_text="qb",
                expected_output=None,
                context=None,
                metadata=None,
                tags=["online"],
                source="online",
            )
            ann_a = EvalAnnotation(
                organization_id=ORG,
                dataset_id=dataset["id"],
                case_id=case_a["id"],
                sample_id=sample_a,
                status="pending",
            )
            ann_b = EvalAnnotation(
                organization_id=ORG,
                dataset_id=dataset["id"],
                case_id=case_b["id"],
                sample_id=sample_b,
                status="pending",
            )
            db.add_all([ann_a, ann_b])
            await db.commit()
            await db.refresh(ann_a)
            await db.refresh(ann_b)
            ann_a_id, ann_b_id = ann_a.id, ann_b.id

        # 人工先评 sample_a：score=4（1-5），样本 status=labeled。
        async with factory() as db:
            manual_a = await eval_service.complete_annotation(
                db,
                organization_id=ORG,
                annotation_id=ann_a_id,
                user_id=USER,
                is_admin=True,
                label="good",
                score=4,
                notes=None,
            )
        assert manual_a["score"] == 4

        # 自动评委随后评 sample_a：人工分与 status 不被覆盖。
        async with factory() as db:
            auto_a = await loop_service.judge_sample(
                db,
                organization_id=ORG,
                sample_id=sample_a,
                evaluator=success,
                judge_model="fake-judge",
                user_id=USER,
            )
        assert auto_a["status"] == "judged"
        assert auto_a["sample"]["judged_score"] == pytest.approx(0.8)
        assert auto_a["sample"]["status"] == "labeled"
        async with factory() as db:
            ann = await db.get(EvalAnnotation, ann_a_id)
            assert ann.score == 4 and ann.status == "done" and ann.label == "good"
            row_a = await db.get(EvalOnlineSample, sample_a)
            assert row_a.judge_status == "judged" and row_a.judged_score == pytest.approx(0.8)

        # sample_b：先自动评分，再人工评分 → 自动分保留，人工分明细仍在 annotation。
        async with factory() as db:
            auto_b = await loop_service.judge_sample(
                db,
                organization_id=ORG,
                sample_id=sample_b,
                evaluator=success,
                judge_model="fake-judge",
                user_id=USER,
            )
        assert auto_b["status"] == "judged"
        async with factory() as db:
            manual_b = await eval_service.complete_annotation(
                db,
                organization_id=ORG,
                annotation_id=ann_b_id,
                user_id=USER,
                is_admin=True,
                label="ok",
                score=2,
                notes=None,
            )
        assert manual_b["score"] == 2
        async with factory() as db:
            row_b = await db.get(EvalOnlineSample, sample_b)
            ann = await db.get(EvalAnnotation, ann_b_id)
            assert row_b.judged_score == pytest.approx(0.8)
            assert row_b.judge_status == "judged"
            assert row_b.status == "labeled"
            assert ann.score == 2
            assert (await db.execute(select(EvalAnnotation))).scalars().all()
    finally:
        await engine.dispose()


async def test_judge_idempotent_missing_input_and_missing_answer(tmp_path):
    engine, factory = await _make_factory(tmp_path)
    try:
        sample_id = await _seed_sample(
            factory, ref="chat:idem", payload={"input": "q", "answer": "a", "context": []}
        )
        first_fake = _FakeEvaluator(
            result=SimpleNamespace(
                faithfulness=0.6, relevancy=0.6, context_precision=0.6, details={}
            )
        )
        async with factory() as db:
            first = await loop_service.judge_sample(
                db,
                organization_id=ORG,
                sample_id=sample_id,
                evaluator=first_fake,
                user_id=USER,
            )
        assert first["status"] == "judged"

        exploding = _FakeEvaluator(exc=RuntimeError("must not be called"))
        async with factory() as db:
            again = await loop_service.judge_sample(
                db,
                organization_id=ORG,
                sample_id=sample_id,
                evaluator=exploding,
                user_id=USER,
            )
        assert again["status"] == "already_judged"
        assert exploding.calls == []

        # force=True 允许显式重评并写入新自动分（仍不触碰人工分）。
        second_fake = _FakeEvaluator(
            result=SimpleNamespace(
                faithfulness=0.9, relevancy=0.9, context_precision=0.9, details={}
            )
        )
        async with factory() as db:
            forced = await loop_service.judge_sample(
                db,
                organization_id=ORG,
                sample_id=sample_id,
                evaluator=second_fake,
                user_id=USER,
                force=True,
            )
        assert forced["status"] == "judged"
        assert forced["sample"]["judged_score"] == pytest.approx(0.9)

        no_answer = await _seed_sample(factory, ref="chat:no-answer", payload={"input": "q"})
        no_input = await _seed_sample(factory, ref="chat:no-input", payload={"answer": "a"})
        for sid, expected_error in ((no_answer, "MISSING_ANSWER"), (no_input, "MISSING_INPUT")):
            async with factory() as db:
                out = await loop_service.judge_sample(
                    db,
                    organization_id=ORG,
                    sample_id=sid,
                    evaluator=exploding,
                    user_id=USER,
                )
            assert out["status"] == "failed"
            assert out["sample"]["judge_error"] == expected_error
            assert out["sample"]["judged_score"] is None
            assert out["sample"]["score_json"] is None
        assert exploding.calls == []
        # 跨组织样本不可见 → 404。
        async with factory() as db:
            with pytest.raises(NotFoundError):
                await loop_service.judge_sample(
                    db,
                    organization_id=999,
                    sample_id=sample_id,
                    evaluator=exploding,
                    user_id=USER,
                )
    finally:
        await engine.dispose()


async def test_judge_public_kb_sample_uses_service_llm_and_org_only_usage(tmp_path, monkeypatch):
    """公开 KB 自动评委：不用创建人个人 LLM key，用量只归属组织（user_id=NULL）。"""
    from app.services.llm_settings_service import LLMResolution

    engine, factory = await _make_factory(tmp_path)
    usage_recorded: list[dict] = []
    evaluator_inits: list[dict] = []

    async def _record_usage(**kwargs):
        usage_recorded.append(kwargs)

    async def _alert_check(_db, **kwargs):
        return None

    monkeypatch.setattr(loop_service, "record_token_usage", _record_usage)
    monkeypatch.setattr(loop_service, "evaluate_regression_alert", _alert_check)

    service_client = object()
    platform_model = "platform-judge"
    org_model = "org-judge-model"

    def _personal_key_used(*_args, **_kwargs):
        raise AssertionError("public_kb auto judge must not read personal LLM key")

    monkeypatch.setattr(
        "app.services.llm_settings_service.build_user_llm_client", _personal_key_used
    )
    monkeypatch.setattr(
        "app.services.llm_settings_service._server_default_resolution",
        lambda: LLMResolution(client=service_client, model=platform_model, source="server"),
    )

    class _FakeRAGEvaluator:
        def __init__(self, *, client=None, model=None):
            evaluator_inits.append({"client": client, "model": model})
            self.model = model
            self.usage_by_model = {model: (120, 30)}

        async def evaluate(self, *, question, answer, context):
            return SimpleNamespace(
                faithfulness=0.8, relevancy=0.9, context_precision=0.7, details={}
            )

    monkeypatch.setattr(loop_service.rag_evaluator, "RAGEvaluator", _FakeRAGEvaluator)
    try:
        sample_id = await _seed_sample(
            factory,
            ref="public_kb:pub-83:req-1",
            source="public_kb",
            payload={"input": "公开问题", "answer": "公开回答", "context": []},
        )
        async with factory() as db:
            # 个人 key 配置真实存在；组织配置了 default_model。
            db.add(
                UserSettings(
                    user_id=USER,
                    preferences={
                        "ai_provider": {
                            "provider": "deepseek",
                            "model": "personal-model",
                            "api_key": "sk-personal-secret",
                            "base_url": "https://api.deepseek.com/v1",
                        }
                    },
                )
            )
            db.add(OrganizationSettings(organization_id=ORG, default_model=org_model))
            await db.commit()

        async with factory() as db:
            out = await loop_service.judge_sample(
                db,
                organization_id=ORG,
                sample_id=sample_id,
                evaluator=None,  # 生产路径
                user_id=USER,  # 即便调用方传入创建人 id，public_kb 也强制系统归属
            )
        assert out["status"] == "judged"
        assert out["sample"]["judge_model"] == org_model
        assert out["sample"]["judged_score"] == pytest.approx(0.8)
        assert out["sample"]["judge_cost_usd"] > 0
        assert evaluator_inits == [{"client": service_client, "model": org_model}]
        assert len(usage_recorded) == 1
        usage = usage_recorded[0]
        assert usage["user_id"] is None
        assert usage["organization_id"] == ORG
        assert usage["source"] == "eval_online_judge"
        assert usage["feature"] == f"eval_online_judge:{sample_id}"
        assert usage["input_tokens"] == 120 and usage["output_tokens"] == 30
    finally:
        await engine.dispose()

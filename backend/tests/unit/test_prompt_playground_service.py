"""Prompt Playground 服务：快照/运行/失败隔离/预算/对比/CSV/提升/对账。

判别性覆盖（标题即变异点）：
- 变体快照不可变：模板之后被改，变体 prompt_text 不变（变异：提升/运行读实时模板 → 红）；
- 有界并发 + 单次超时：一条失败/超时不中断其他变体（变异：gather 不隔离 → 红）；
- 预算闸门在每次调用前：超限后不再发起新调用（变异：跳过闸门 → 调用次数断言红）；
- 对比聚合与人工评分；CSV 只含结构化指标（变异：导出答案/prompt → sentinel 红）；
- 提升追加新版本且历史行不变、幂等（变异：覆盖历史 → 内容断言红）；
- reset 把遗留 running 行如实标 failed(INTERRUPTED)，可续跑。
"""

import asyncio
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.models  # noqa: F401
from app.core.database import Base
from app.exceptions import QuotaExceededError
from app.models.organization import Organization
from app.models.prompt import PromptTemplate
from app.models.prompt_playground import (
    PromptExperiment,
    PromptExperimentPromotion,
    PromptVariant,
    PromptVariantRun,
)
from app.models.prompt_version import PromptTemplateVersion
from app.models.retrieval_eval import RetrievalEvalCase
from app.models.user import User
from app.schemas.prompt_playground import ExperimentCreate
from app.services import prompt_playground_service as service

ORG = 1
OTHER_ORG = 2
USER = 1

PROMPT_SENTINEL = "SECRET-PROMPT-别导出-8f1a"
ANSWER_SENTINEL = "SECRET-ANSWER-别导出-3c9d"


@pytest.fixture
async def factory(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'playground.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as db:
        db.add(Organization(id=ORG, name="Org", owner_id=0))
        db.add(Organization(id=OTHER_ORG, name="Other", owner_id=0))
        db.add(
            User(
                id=USER,
                username="tester",
                email="tester@example.com",
                hashed_password="x",
                is_active=True,
                organization_id=ORG,
            )
        )
        await db.commit()
    yield maker
    await engine.dispose()


async def _seed_template(
    factory, *, content: str = "旧提示词：请回答。", name: str = "模板A"
) -> int:
    async with factory() as db:
        template = PromptTemplate(
            name=name,
            content=content,
            description="d",
            is_active=False,
            is_system=False,
            scope="organization",
            organization_id=ORG,
            category="general",
            version=1,
            creator_id=USER,
        )
        db.add(template)
        await db.flush()
        db.add(
            PromptTemplateVersion(
                prompt_id=template.id,
                version=1,
                name=name,
                content=content,
                creator_id=USER,
            )
        )
        await db.commit()
        return int(template.id)


def _payload(
    *,
    name: str = "实验A",
    variants: list[dict] | None = None,
    dataset: dict | None = None,
) -> ExperimentCreate:
    return ExperimentCreate.model_validate(
        {
            "name": name,
            "description": "批次六十三",
            "dataset": dataset
            or {
                "kind": "custom",
                "cases": [
                    {"case_id": "c1", "question": "第3条规定了什么？"},
                    {"case_id": "c2", "question": "预算上限是多少？"},
                ],
            },
            "variants": variants
            or [
                {"name": "A", "prompt": PROMPT_SENTINEL, "model": "deepseek-chat"},
                {"name": "B", "prompt": "你是助手。", "model": "deepseek-chat"},
            ],
        }
    )


class _Completer:
    """按问题/变体构造确定性响应；可注入异常与延迟。"""

    def __init__(self, handler):
        self.handler = handler
        self.calls: list[tuple[str, str]] = []
        self.inflight = 0
        self.max_inflight = 0

    async def __call__(self, messages, model, params):
        self.calls.append((messages[0]["content"], messages[1]["content"]))
        self.inflight += 1
        self.max_inflight = max(self.max_inflight, self.inflight)
        try:
            return await self.handler(messages, model, params)
        finally:
            self.inflight -= 1


def _completion(answer: str, *, tokens_in: int = 10, tokens_out: int = 5):
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=answer))],
        usage=SimpleNamespace(prompt_tokens=tokens_in, completion_tokens=tokens_out),
    )


async def _runs(factory, experiment_id: str) -> list[PromptVariantRun]:
    async with factory() as db:
        variants = (
            (
                await db.execute(
                    select(PromptVariant).where(PromptVariant.experiment_id == experiment_id)
                )
            )
            .scalars()
            .all()
        )
        ids = [variant.id for variant in variants]
        return (
            (await db.execute(select(PromptVariantRun).where(PromptVariantRun.variant_id.in_(ids))))
            .scalars()
            .all()
        )


async def _claim(factory, experiment_id: str):
    async with factory() as db:
        return await service.claim_run(db, organization_id=ORG, experiment_id=experiment_id)


# ── 1. 创建：数据集解析 + 模板快照不可变 ───────────────────────────────────


@pytest.mark.asyncio
async def test_create_snapshots_dataset_and_template_immutable(factory):
    template_id = await _seed_template(factory)
    async with factory() as db:
        db.add(
            RetrievalEvalCase(
                id="eval-case-1",
                organization_id=ORG,
                name="已存用例",
                query="付款期限是多少？",
                expected_document_ids=["doc-1"],
                tags=["contract"],
                created_by=USER,
            )
        )
        await db.commit()
    payload = _payload(
        variants=[
            {"name": "内联", "prompt": PROMPT_SENTINEL, "model": "deepseek-chat"},
            {
                "name": "模板",
                "prompt_template_id": template_id,
                "model": "deepseek-chat",
                "params": {"temperature": 0.2, "top_p": 0.9, "max_tokens": 256},
            },
        ]
    )
    async with factory() as db:
        experiment = await service.create_experiment(
            db, organization_id=ORG, user_id=USER, payload=payload
        )
    assert experiment.status == "draft"
    assert experiment.dataset_case_count == 2
    assert experiment.dataset_json["kind"] == "custom"
    async with factory() as db:
        variants = (
            (
                await db.execute(
                    select(PromptVariant)
                    .where(PromptVariant.experiment_id == experiment.id)
                    .order_by(PromptVariant.name)
                )
            )
            .scalars()
            .all()
        )
        variant_by_name = {variant.name: variant for variant in variants}
        # 改源模板：快照必须不变（变异：运行/提升读实时模板 → 此断言红）。
        source = await db.get(PromptTemplate, template_id)
        source.content = "新模板内容-不应进入快照"
        await db.commit()
    template_variant = variant_by_name["模板"]
    inline_variant = variant_by_name["内联"]
    assert template_variant.prompt_text == "旧提示词：请回答。"
    assert template_variant.params == {"temperature": 0.2, "top_p": 0.9, "max_tokens": 256}
    assert template_variant.prompt_template_version == 1
    assert inline_variant.prompt_text == PROMPT_SENTINEL
    assert inline_variant.prompt_template_id is None

    # retrieval_eval 数据集解析 + 跨组织/不存在显式失败
    eval_payload = _payload(
        name="检索用例实验",
        dataset={"kind": "retrieval_eval", "case_ids": ["eval-case-1"]},
    )
    async with factory() as db:
        experiment2 = await service.create_experiment(
            db, organization_id=ORG, user_id=USER, payload=eval_payload
        )
    assert experiment2.dataset_json["cases"][0]["question"] == "付款期限是多少？"
    assert experiment2.dataset_json["cases"][0]["expected_document_ids"] == ["doc-1"]
    bad_payload = _payload(
        name="跨组织用例",
        dataset={"kind": "retrieval_eval", "case_ids": ["eval-case-1"]},
    )
    from app.exceptions import ValidationError

    async with factory() as db:
        with pytest.raises(ValidationError):
            await service.create_experiment(
                db, organization_id=OTHER_ORG, user_id=USER, payload=bad_payload
            )


# ── 2. 运行：有界并发 / 超时 / 失败隔离 / clause_hit ───────────────────────


@pytest.mark.asyncio
async def test_execute_bounded_concurrency_timeout_and_failure_isolation(factory):
    dataset = {
        "kind": "custom",
        "cases": [
            {
                "case_id": "c1",
                "question": "第3条规定了什么？",
                "gold_clauses": ["第3条"],
            },
            {"case_id": "c2", "question": "第9条规定了什么？"},
            {"case_id": "c3", "question": "慢问题"},
        ],
    }
    async with factory() as db:
        experiment = await service.create_experiment(
            db, organization_id=ORG, user_id=USER, payload=_payload(dataset=dataset)
        )
    experiment, scheduled = await _claim(factory, experiment.id)
    assert scheduled == 6 and experiment.status == "running"

    async def handler(messages, model, params):
        system = messages[0]["content"]
        user = messages[1]["content"]
        if system == PROMPT_SENTINEL and user.startswith("慢问题"):
            await asyncio.sleep(0.3)
            return _completion("慢答案")
        if system == PROMPT_SENTINEL and user.startswith("第9条"):
            raise RuntimeError("upstream failed")
        if user.startswith("第3条"):
            return _completion("依据第3条，期限为30天。")
        return _completion("普通答案")

    completer = _Completer(handler)
    recorded: list[dict] = []

    async def _record(**kwargs):
        recorded.append(kwargs)

    await service.execute_experiment(
        factory,
        organization_id=ORG,
        experiment_id=experiment.id,
        llm_completer=completer,
        timeout_seconds=0.05,
        max_concurrency=2,
        quota_check=lambda: _noop(),
        record_usage=_record,
    )
    runs = await _runs(factory, experiment.id)
    assert len(runs) == 6
    by_key = {(run.variant_id, run.case_id): run for run in runs}
    variants = {}
    async with factory() as db:
        for variant in (
            await db.execute(
                select(PromptVariant).where(PromptVariant.experiment_id == experiment.id)
            )
        ).scalars():
            variants[variant.id] = variant.name
    a_runs = [by_key[key] for key in by_key if variants[key[0]] == "A"]
    b_runs = [by_key[key] for key in by_key if variants[key[0]] == "B"]
    assert all(run.status == "completed" for run in b_runs)
    a_by_case = {run.case_id: run for run in a_runs}
    assert a_by_case["c1"].status == "completed"
    assert a_by_case["c1"].answer.startswith("依据第3条")
    assert a_by_case["c1"].score_json["clause_hit"]["hit"] is True
    assert a_by_case["c2"].status == "failed"
    assert a_by_case["c2"].error_code == "LLM_ERROR"
    assert a_by_case["c3"].status == "failed"
    assert a_by_case["c3"].error_code == "LLM_TIMEOUT"
    # 失败不中断其他变体；并发被上限约束且确实并行。
    assert 2 <= completer.max_inflight <= 2
    assert recorded, "成功的调用必须写组织用量事实源"
    async with factory() as db:
        refreshed = await db.get(PromptExperiment, experiment.id)
    assert refreshed.status == "completed"
    assert refreshed.completed_at is not None


async def _noop(*args, **kwargs):
    return None


# ── 3. 预算闸门：每次调用前检查，超限即停止且不无限重试 ─────────────────────


@pytest.mark.asyncio
async def test_budget_gate_is_checked_before_every_call(factory):
    async with factory() as db:
        experiment = await service.create_experiment(
            db, organization_id=ORG, user_id=USER, payload=_payload()
        )
    await _claim(factory, experiment.id)
    calls = 0
    gates = 0

    async def handler(messages, model, params):
        nonlocal calls
        calls += 1
        return _completion("ok")

    async def quota():
        nonlocal gates
        gates += 1
        if gates >= 2:
            raise QuotaExceededError(
                detail={"used": 100, "quota": 100, "reset_at": "2027-01-01T00:00:00+00:00"}
            )

    await service.execute_experiment(
        factory,
        organization_id=ORG,
        experiment_id=experiment.id,
        llm_completer=_Completer(handler),
        timeout_seconds=5,
        max_concurrency=1,
        quota_check=quota,
        record_usage=_noop,
    )
    runs = await _runs(factory, experiment.id)
    assert calls == 1
    assert gates == 2  # 第一次放行、第二次拒绝；之后 stop 不再检查
    failed = [run for run in runs if run.status == "failed"]
    assert len(failed) == 3
    assert {run.error_code for run in failed} == {
        "ORG_TOKEN_QUOTA_EXCEEDED",
        "BUDGET_EXCEEDED",
    }


# ── 4. 对比 / 人工评分 / CSV 无答案与 prompt ──────────────────────────────


@pytest.mark.asyncio
async def test_compare_manual_score_and_csv_excludes_secrets(factory):
    template_id = await _seed_template(factory)
    async with factory() as db:
        experiment = await service.create_experiment(
            db,
            organization_id=ORG,
            user_id=USER,
            payload=_payload(
                variants=[
                    {"name": "内联", "prompt": PROMPT_SENTINEL, "model": "deepseek-chat"},
                    {
                        "name": "模板",
                        "prompt_template_id": template_id,
                        "model": "deepseek-chat",
                    },
                ]
            ),
        )
        variants = (
            (
                await db.execute(
                    select(PromptVariant)
                    .where(PromptVariant.experiment_id == experiment.id)
                    .order_by(PromptVariant.name)
                )
            )
            .scalars()
            .all()
        )
        first, second = variants
        db.add(
            PromptVariantRun(
                id="run-1",
                organization_id=ORG,
                variant_id=first.id,
                case_id="c1",
                case_index=0,
                status="completed",
                answer=ANSWER_SENTINEL,
                citations=[{"index": 1, "doc_id": "doc-1"}],
                latency_ms=100,
                tokens_in=10,
                tokens_out=5,
                cost_usd=Decimal("0.000100"),
                score_json={"clause_hit": {"hit": True, "gold": ["第3条"], "matched": ["第3条"]}},
                completed_at=service._now(),
            )
        )
        db.add(
            PromptVariantRun(
                id="run-2",
                organization_id=ORG,
                variant_id=second.id,
                case_id="c1",
                case_index=0,
                status="failed",
                error_code="LLM_TIMEOUT",
                completed_at=service._now(),
            )
        )
        await db.commit()
    async with factory() as db:
        comparison = await service.compare_experiment(
            db, organization_id=ORG, experiment_id=experiment.id, viewer_is_admin=True
        )
    assert comparison["variants"][0]["clause_hit_rate"] == 1.0
    assert comparison["variants"][1]["error_codes"] == {"LLM_TIMEOUT": 1}
    assert comparison["variants"][1]["latency_ms_avg"] is None, "失败行不参与延迟均值"

    async with factory() as db:
        run = await service.score_run_manually(
            db,
            organization_id=ORG,
            experiment_id=experiment.id,
            run_id="run-1",
            score=4,
            note="人工看过",
            user_id=USER,
        )
    assert run.score_json["manual"]["score"] == 4

    async with factory() as db:
        _, content = await service.experiment_csv(
            db, organization_id=ORG, experiment_id=experiment.id, viewer_is_admin=True
        )
    # CSV 首列与指标列保留；答案/prompt/上下文正文绝不出现在导出里。
    assert content.splitlines()[0].startswith("experiment_id,experiment_name,variant_id")
    assert ANSWER_SENTINEL not in content
    assert PROMPT_SENTINEL not in content
    assert "sk-" not in content
    assert "4" in content and "LLM_TIMEOUT" in content
    # 公式注入防护：以 = + - @ 开头的单元格必须加 ' 前缀。
    assert service._csv_cell("=SUM(1,1)").startswith("'=")
    assert service._csv_cell("@cmd").startswith("'@")
    assert service._csv_cell("normal") == "normal"


# ── 5. 提升：追加新版本、历史不变、幂等；内联变体新建组织模板 ───────────────


@pytest.mark.asyncio
async def test_promote_appends_new_version_and_keeps_history(factory):
    template_id = await _seed_template(factory, content="历史内容-OLD")
    async with factory() as db:
        experiment = await service.create_experiment(
            db,
            organization_id=ORG,
            user_id=USER,
            payload=_payload(
                variants=[
                    {
                        "name": "模板变体",
                        "prompt_template_id": template_id,
                        "model": "deepseek-chat",
                    },
                    {"name": "内联变体", "prompt": "内联新提示词", "model": "deepseek-chat"},
                ]
            ),
        )
        experiment.status = "completed"
        experiment.completed_at = service._now()
        await db.commit()
        variants = (
            (
                await db.execute(
                    select(PromptVariant)
                    .where(PromptVariant.experiment_id == experiment.id)
                    .order_by(PromptVariant.name)
                )
            )
            .scalars()
            .all()
        )
    template_variant = next(v for v in variants if v.prompt_template_id == template_id)
    inline_variant = next(v for v in variants if v.prompt_template_id is None)
    # 让被提升变体的快照与旧版本内容不同，才能断言「新版本写入了变体内容」。
    async with factory() as db:
        row = await db.get(PromptVariant, template_variant.id)
        row.prompt_text = "提升新提示词-V2"
        await db.commit()
    template_variant.prompt_text = "提升新提示词-V2"

    async with factory() as db:
        first = await service.promote_variant(
            db,
            organization_id=ORG,
            experiment_id=experiment.id,
            variant_id=template_variant.id,
            user_id=USER,
        )
    assert first["created_new_template"] is False
    assert first["version"] == 2
    async with factory() as db:
        template = await db.get(PromptTemplate, template_id)
        versions = (
            (
                await db.execute(
                    select(PromptTemplateVersion)
                    .where(PromptTemplateVersion.prompt_id == template_id)
                    .order_by(PromptTemplateVersion.version)
                )
            )
            .scalars()
            .all()
        )
    assert template.content == "提升新提示词-V2"
    assert template.version == 2
    assert [row.version for row in versions] == [1, 2]
    assert versions[0].content == "历史内容-OLD", "历史版本行绝不能被覆盖"
    assert versions[1].content == "提升新提示词-V2"

    # 幂等：再次提升不追加 v3。
    async with factory() as db:
        again = await service.promote_variant(
            db,
            organization_id=ORG,
            experiment_id=experiment.id,
            variant_id=template_variant.id,
            user_id=USER,
        )
    assert again["idempotent"] is True and again["version"] == 2
    async with factory() as db:
        count = len(
            (
                await db.execute(
                    select(PromptTemplateVersion).where(
                        PromptTemplateVersion.prompt_id == template_id
                    )
                )
            )
            .scalars()
            .all()
        )
    assert count == 2

    async with factory() as db:
        created = await service.promote_variant(
            db,
            organization_id=ORG,
            experiment_id=experiment.id,
            variant_id=inline_variant.id,
            user_id=USER,
        )
    assert created["created_new_template"] is True
    async with factory() as db:
        new_template = await db.get(PromptTemplate, created["template_id"])
    assert new_template.organization_id == ORG
    assert new_template.scope == "organization"
    assert new_template.is_active is False, "提升不得静默激活线上提示词"
    assert new_template.content == "内联新提示词"


@pytest.mark.asyncio
async def test_promote_after_restore_does_not_reuse_existing_version(factory):
    """回滚只移动当前指针（指针可小于历史最大版本），提升必须追加 v3。"""
    template_id = await _seed_template(factory, content="C1")
    async with factory() as db:
        template = await db.get(PromptTemplate, template_id)
        # 模拟 v1 -> v2（v2 行与内容对齐）后回滚到 v1：指针=1，历史最大=2。
        db.add(
            PromptTemplateVersion(
                prompt_id=template_id,
                version=2,
                name=template.name,
                content="C2",
                creator_id=USER,
            )
        )
        template.content = "C1"
        template.version = 1
        await db.commit()

    async with factory() as db:
        experiment = await service.create_experiment(
            db,
            organization_id=ORG,
            user_id=USER,
            payload=_payload(
                variants=[
                    {
                        "name": "模板变体",
                        "prompt_template_id": template_id,
                        "model": "deepseek-chat",
                    },
                    {"name": "内联变体", "prompt": "内联新提示词", "model": "deepseek-chat"},
                ]
            ),
        )
        experiment.status = "completed"
        experiment.completed_at = service._now()
        await db.commit()
        variant = (
            await db.execute(
                select(PromptVariant).where(
                    PromptVariant.experiment_id == experiment.id,
                    PromptVariant.prompt_template_id == template_id,
                )
            )
        ).scalar_one()
        variant.prompt_text = "提升新提示词-V3"
        await db.commit()
        experiment_id = experiment.id
        variant_id = variant.id

    async with factory() as db:
        result = await service.promote_variant(
            db,
            organization_id=ORG,
            experiment_id=experiment_id,
            variant_id=variant_id,
            user_id=USER,
        )
    assert result["created_new_template"] is False
    assert result["version"] == 3, "不得按回滚指针 +1 复用已存在的 v2"

    async with factory() as db:
        template = await db.get(PromptTemplate, template_id)
        versions = (
            (
                await db.execute(
                    select(PromptTemplateVersion)
                    .where(PromptTemplateVersion.prompt_id == template_id)
                    .order_by(PromptTemplateVersion.version)
                )
            )
            .scalars()
            .all()
        )
    assert template.version == 3
    assert template.content == "提升新提示词-V3"
    assert [row.version for row in versions] == [1, 2, 3]
    assert versions[1].content == "C2", "既有历史版本不得被覆盖"
    assert versions[2].content == "提升新提示词-V3"


# ── 6. reset 对账：遗留 running → failed(INTERRUPTED)，可续跑 ───────────────


@pytest.mark.asyncio
async def test_reset_and_startup_reconcile_mark_interrupted(factory):
    async with factory() as db:
        experiment = await service.create_experiment(
            db, organization_id=ORG, user_id=USER, payload=_payload()
        )
    await _claim(factory, experiment.id)
    # 模拟进程崩溃：一行卡在 running。
    async with factory() as db:
        variant = (
            (
                await db.execute(
                    select(PromptVariant).where(PromptVariant.experiment_id == experiment.id)
                )
            )
            .scalars()
            .first()
        )
        db.add(
            PromptVariantRun(
                id="stale-run",
                organization_id=ORG,
                variant_id=variant.id,
                case_id="c1",
                case_index=0,
                status="running",
            )
        )
        await db.commit()
    async with factory() as db:
        reset = await service.reset_experiment(db, organization_id=ORG, experiment_id=experiment.id)
    assert reset.status == "draft"
    async with factory() as db:
        stale = await db.get(PromptVariantRun, "stale-run")
    assert stale.status == "failed"
    assert stale.error_code == "INTERRUPTED"

    # 启动对账只回收心跳超龄的租约（多副本下不得误杀活实验）。
    async with factory() as db:
        experiment2 = await service.create_experiment(
            db, organization_id=ORG, user_id=USER, payload=_payload(name="崩溃实验")
        )
    await _claim(factory, experiment2.id)
    async with factory() as db:
        stale_experiment = await db.get(PromptExperiment, experiment2.id)
        stale_experiment.heartbeat_at = service._now() - timedelta(
            seconds=service.STALE_HEARTBEAT_SECONDS + 60
        )
        await db.commit()
    recovered = await service.reconcile_interrupted_experiments(factory)
    assert recovered >= 1
    async with factory() as db:
        refreshed = await db.get(PromptExperiment, experiment2.id)
    assert refreshed.status == "draft"

    async with factory() as db:
        live_experiment = await service.create_experiment(
            db, organization_id=ORG, user_id=USER, payload=_payload(name="活实验")
        )
    await _claim(factory, live_experiment.id)
    await service.reconcile_interrupted_experiments(factory)
    async with factory() as db:
        still_running = await db.get(PromptExperiment, live_experiment.id)
    assert still_running.status == "running", "心跳新鲜的租约不得被其它副本回收"


# ── 7. 提升安全：已激活模板不改线上；未固化内容先入历史 ─────────────────────


@pytest.mark.asyncio
async def test_promote_active_template_is_not_silently_changed(factory):
    async with factory() as db:
        active = PromptTemplate(
            name="线上模板",
            content="线上内容",
            description=None,
            is_active=True,
            is_system=False,
            scope="organization",
            organization_id=ORG,
            category="general",
            version=1,
            creator_id=USER,
        )
        db.add(active)
        await db.flush()
        db.add(
            PromptTemplateVersion(
                prompt_id=active.id,
                version=1,
                name=active.name,
                content=active.content,
                creator_id=USER,
            )
        )
        await db.commit()
        active_id = int(active.id)
    async with factory() as db:
        experiment = await service.create_experiment(
            db,
            organization_id=ORG,
            user_id=USER,
            payload=_payload(
                variants=[
                    {
                        "name": "线上变体",
                        "prompt_template_id": active_id,
                        "model": "deepseek-chat",
                    },
                    {"name": "内联", "prompt": "x", "model": "deepseek-chat"},
                ]
            ),
        )
        experiment.status = "completed"
        await db.commit()
        variant = (
            await db.execute(
                select(PromptVariant).where(
                    PromptVariant.experiment_id == experiment.id,
                    PromptVariant.prompt_template_id == active_id,
                )
            )
        ).scalar_one()
        variant_id = variant.id
    async with factory() as db:
        result = await service.promote_variant(
            db,
            organization_id=ORG,
            experiment_id=experiment.id,
            variant_id=variant_id,
            user_id=USER,
        )
    assert result["created_new_template"] is True
    assert result["template_id"] != active_id
    async with factory() as db:
        active_after = await db.get(PromptTemplate, active_id)
        new_template = await db.get(PromptTemplate, result["template_id"])
    assert active_after.content == "线上内容", "已激活模板不得被提升静默改内容"
    assert active_after.version == 1 and active_after.is_active is True
    assert new_template.is_active is False
    assert new_template.content == "线上内容"

    # 未固化内容（模拟既有编辑路径只改主表）先写历史，再做提升 → 内容不丢。
    inactive_id = await _seed_template(factory, content="C1")
    async with factory() as db:
        template = await db.get(PromptTemplate, inactive_id)
        template.content = "C3-未固化"
        template.version = 2
        await db.commit()
    async with factory() as db:
        experiment2 = await service.create_experiment(
            db,
            organization_id=ORG,
            user_id=USER,
            payload=_payload(
                variants=[
                    {
                        "name": "变体",
                        "prompt_template_id": inactive_id,
                        "model": "deepseek-chat",
                    },
                    {"name": "内联2", "prompt": "y", "model": "deepseek-chat"},
                ]
            ),
        )
        experiment2.status = "completed"
        await db.commit()
        variant2 = (
            await db.execute(
                select(PromptVariant).where(
                    PromptVariant.experiment_id == experiment2.id,
                    PromptVariant.prompt_template_id == inactive_id,
                )
            )
        ).scalar_one()
        variant2.prompt_text = "PROMOTED"
        await db.commit()
        variant2_id = variant2.id
    async with factory() as db:
        promoted = await service.promote_variant(
            db,
            organization_id=ORG,
            experiment_id=experiment2.id,
            variant_id=variant2_id,
            user_id=USER,
        )
    assert promoted["created_new_template"] is False
    async with factory() as db:
        versions = (
            (
                await db.execute(
                    select(PromptTemplateVersion)
                    .where(PromptTemplateVersion.prompt_id == inactive_id)
                    .order_by(PromptTemplateVersion.version)
                )
            )
            .scalars()
            .all()
        )
    contents = [row.content for row in versions]
    assert "C3-未固化" in contents, "未固化内容必须先写入历史，提升不得使其丢失"
    assert "PROMOTED" in contents
    assert promoted["version"] == 4  # v1(C1) → preserve v3(C3) → promoted v4


# ── 8. 租约围栏：reset 后旧执行者不得写回结果/状态 ─────────────────────────


@pytest.mark.asyncio
async def test_reset_fences_live_run_writes(factory):
    async with factory() as db:
        experiment = await service.create_experiment(
            db,
            organization_id=ORG,
            user_id=USER,
            payload=_payload(),
        )
    await _claim(factory, experiment.id)
    started = asyncio.Event()
    release = asyncio.Event()

    async def handler(messages, model, params):
        started.set()
        await release.wait()
        return _completion("迟到的答案")

    task = asyncio.create_task(
        service.execute_experiment(
            factory,
            organization_id=ORG,
            experiment_id=experiment.id,
            llm_completer=_Completer(handler),
            timeout_seconds=10,
            max_concurrency=1,
            quota_check=lambda: _noop(),
            record_usage=_noop,
        )
    )
    await asyncio.wait_for(started.wait(), timeout=5)
    async with factory() as db:
        reset = await service.reset_experiment(db, organization_id=ORG, experiment_id=experiment.id)
    assert reset.status == "draft"
    release.set()
    await asyncio.wait_for(task, timeout=10)
    runs = await _runs(factory, experiment.id)
    async with factory() as db:
        refreshed = await db.get(PromptExperiment, experiment.id)
    assert refreshed.status == "draft", "旧 token 不得把实验改回 completed"
    assert all(run.status != "completed" for run in runs), "reset 后不得写回迟到答案"
    assert all(run.error_code == "INTERRUPTED" for run in runs)


# ── 9. 并发提升：唯一台账幂等，重试不再 MultipleResultsFound ──────────────


@pytest.mark.asyncio
async def test_concurrent_promote_is_idempotent_and_retry_safe(factory):
    template_id = await _seed_template(factory, content="并发旧内容")
    async with factory() as db:
        experiment = await service.create_experiment(
            db,
            organization_id=ORG,
            user_id=USER,
            payload=_payload(
                variants=[
                    {
                        "name": "模板变体",
                        "prompt_template_id": template_id,
                        "model": "deepseek-chat",
                    },
                    {"name": "内联变体", "prompt": "x", "model": "deepseek-chat"},
                ]
            ),
        )
        experiment.status = "completed"
        experiment.completed_at = service._now()
        await db.commit()
        variant = (
            await db.execute(
                select(PromptVariant).where(
                    PromptVariant.experiment_id == experiment.id,
                    PromptVariant.prompt_template_id == template_id,
                )
            )
        ).scalar_one()
        variant_id = variant.id
        experiment_id = experiment.id

    async def do_promote():
        async with factory() as db:
            return await service.promote_variant(
                db,
                organization_id=ORG,
                experiment_id=experiment_id,
                variant_id=variant_id,
                user_id=USER,
            )

    results = await asyncio.gather(do_promote(), do_promote(), return_exceptions=True)
    errors = [result for result in results if isinstance(result, BaseException)]
    assert not errors, f"并发提升不得抛异常: {errors}"
    assert sum(1 for result in results if result["idempotent"] is False) == 1

    async with factory() as db:
        versions = (
            (
                await db.execute(
                    select(PromptTemplateVersion)
                    .where(PromptTemplateVersion.prompt_id == template_id)
                    .order_by(PromptTemplateVersion.version)
                )
            )
            .scalars()
            .all()
        )
        promotions = (
            (
                await db.execute(
                    select(PromptExperimentPromotion).where(
                        PromptExperimentPromotion.experiment_id == experiment_id,
                        PromptExperimentPromotion.variant_id == variant_id,
                    )
                )
            )
            .scalars()
            .all()
        )
    assert [row.version for row in versions] == [1, 2], "并发提升只能追加一个 v2"
    assert len(promotions) == 1

    # 重试：必须幂等返回，不得因历史 marker 重复触发 MultipleResultsFound。
    retry = await do_promote()
    assert retry["idempotent"] is True
    assert retry["version"] == 2
    async with factory() as db:
        count = len(
            (
                await db.execute(
                    select(PromptTemplateVersion).where(
                        PromptTemplateVersion.prompt_id == template_id
                    )
                )
            )
            .scalars()
            .all()
        )
    assert count == 2


# ── 10. reset 固定观察到的 run_token：不误杀更新租约 ───────────────────────


@pytest.mark.asyncio
async def test_reset_pins_observed_token_and_does_not_kill_newer_lease(factory):
    async with factory() as db:
        experiment = await service.create_experiment(
            db, organization_id=ORG, user_id=USER, payload=_payload()
        )
    await _claim(factory, experiment.id)
    async with factory() as db:
        observed = await service.get_experiment_for_admin(
            db, organization_id=ORG, experiment_id=experiment.id
        )
        observed_token = observed.run_token
    assert observed_token

    # 模拟：执行者完成旧租约后，管理员又启动了一次（新 token B）。
    async with factory() as db:
        await db.execute(
            update(PromptExperiment)
            .where(PromptExperiment.id == experiment.id)
            .values(status="completed", run_token=None, heartbeat_at=None)
        )
        await db.execute(
            update(PromptExperiment)
            .where(PromptExperiment.id == experiment.id)
            .values(
                status="running",
                run_token="newer-lease-token",
                heartbeat_at=service._now(),
            )
        )
        await db.commit()

    async with factory() as db:
        applied = await service._reset_lease_if_token(
            db,
            organization_id=ORG,
            experiment_id=experiment.id,
            expected_run_token=observed_token,
        )
        await db.commit()
    assert applied is False, "旧 reset 不得匹配新租约"
    async with factory() as db:
        fresh = await db.get(PromptExperiment, experiment.id)
    assert fresh.status == "running"
    assert fresh.run_token == "newer-lease-token"


# ── 11. CancelledError：取消后不留 running 行/租约 ─────────────────────────


@pytest.mark.asyncio
async def test_cancelled_run_cleans_up_running_rows_and_lease(factory):
    async with factory() as db:
        experiment = await service.create_experiment(
            db, organization_id=ORG, user_id=USER, payload=_payload()
        )
    experiment, _ = await _claim(factory, experiment.id)
    started = asyncio.Event()
    never = asyncio.Event()

    async def handler(messages, model, params):
        started.set()
        await never.wait()
        return _completion("never")

    task = asyncio.create_task(
        service.execute_experiment(
            factory,
            organization_id=ORG,
            experiment_id=experiment.id,
            llm_completer=_Completer(handler),
            timeout_seconds=30,
            max_concurrency=1,
            quota_check=lambda: _noop(),
            record_usage=_noop,
        )
    )
    await asyncio.wait_for(started.wait(), timeout=5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    runs = await _runs(factory, experiment.id)
    async with factory() as db:
        refreshed = await db.get(PromptExperiment, experiment.id)
    assert refreshed.status == "draft"
    assert refreshed.run_token is None
    assert runs, "预建的 running 行必须被对账"
    assert all(run.status == "failed" for run in runs)
    assert all(run.error_code == "INTERRUPTED" for run in runs)

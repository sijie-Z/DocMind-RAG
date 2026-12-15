"""批次八十三 C：在线看板聚合 + 回归告警（阈值/去重/通知/outbox/审计无正文）。

判别：看板统计采样量/完成率/自动与人工分布/成本并支持窗口/来源/数据集过滤；
回归告警默认关闭、低于阈值才触发、同窗口重复检查 dedupe 不重复通知/outbox、
跨窗口可再次告警、审计与通知均不含样本正文。
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.models  # noqa: F401 — 注册全部表
from app.core.database import Base
from app.exceptions import NotFoundError, ValidationError
from app.models.eval_platform import (
    EvalAnnotation,
    EvalDataset,
    EvalDatasetCase,
    EvalOnlineSample,
    EvalRegressionAlert,
    EvalSamplingSettings,
)
from app.models.notification import Notification
from app.models.notification_outbox import NotificationOutbox
from app.models.organization import Organization
from app.models.organization_settings import OrganizationSettings
from app.models.rbac import (
    ORG_ADMIN_ROLE_NAME,
    Role,
    user_organization_role_association,
)
from app.models.user import User
from app.services import email_service
from app.services import eval_online_loop_service as loop_service
from app.services import eval_platform_service as eval_service

ORG = 1
USER = 7
pytestmark = pytest.mark.asyncio

SECRET_BODY = "confidential-contract-body-should-never-leak"


async def _make_factory(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'batch83-dash.db'}")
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
                    email="admin@example.com",
                    hashed_password="x",
                    role="admin",
                    organization_id=ORG,
                    is_active=True,
                ),
            ]
        )
        await db.flush()
        role = Role(name=ORG_ADMIN_ROLE_NAME, description="org admin", is_system_role=False)
        db.add(role)
        await db.flush()
        await db.execute(
            user_organization_role_association.insert(),
            [{"user_id": USER, "organization_id": ORG, "role_id": role.id}],
        )
        await db.commit()
    return engine, factory


def _sample(
    *,
    ref: str,
    source: str = "chat",
    captured_at: datetime,
    judged_score: float | None = None,
    judge_status: str | None = None,
    judge_cost_usd: float | None = None,
    judge_model: str | None = None,
    status: str = "pending",
    dataset_case_id: int | None = None,
    org: int = ORG,
) -> EvalOnlineSample:
    return EvalOnlineSample(
        organization_id=org,
        source=source,
        run_ref=ref,
        source_ref=ref,
        sample_rate=1.0,
        payload_hash=f"hash-{ref}",
        payload_json={"input": SECRET_BODY, "answer": SECRET_BODY},
        redaction_count=0,
        status=status,
        dataset_case_id=dataset_case_id,
        judged_score=judged_score,
        judge_status=judge_status,
        judge_annotator="auto" if judge_status else None,
        judge_model=judge_model,
        judge_cost_usd=judge_cost_usd,
        captured_at=captured_at,
        created_at=captured_at,
    )


async def test_dashboard_aggregates_counts_scores_cost_and_filters(tmp_path):
    engine, factory = await _make_factory(tmp_path)
    try:
        now = datetime(2026, 2, 10, 12, 0, 0)
        async with factory() as db:
            dataset = EvalDataset(
                organization_id=ORG,
                name="dash",
                scope="org",
                owner_key="org",
                created_by=USER,
            )
            other_dataset = EvalDataset(
                organization_id=2,
                name="other",
                scope="org",
                owner_key="org",
                created_by=USER,
            )
            db.add_all([dataset, other_dataset])
            await db.flush()
            case = EvalDatasetCase(
                dataset_id=dataset.id,
                case_key="online:1",
                input_text="q",
                source="online",
            )
            case2 = EvalDatasetCase(
                dataset_id=dataset.id,
                case_key="online:2",
                input_text="q2",
                source="online",
            )
            db.add_all([case, case2])
            await db.flush()
            rows = [
                _sample(
                    ref="s1",
                    source="chat",
                    captured_at=now - timedelta(days=1),
                    judged_score=0.8,
                    judge_status="judged",
                    judge_cost_usd=0.002,
                    judge_model="fake-judge",
                    dataset_case_id=case.id,
                ),
                _sample(
                    ref="s2",
                    source="agent",
                    captured_at=now - timedelta(days=2),
                    judged_score=0.5,
                    judge_status="judged",
                    judge_cost_usd=0.001,
                    judge_model="fake-judge",
                    status="labeled",
                ),
                _sample(
                    ref="s3",
                    source="public_kb",
                    captured_at=now - timedelta(days=3),
                    judge_status="failed",
                ),
                _sample(
                    ref="s4",
                    source="chat",
                    captured_at=now - timedelta(days=4),
                    judge_status="skipped_budget",
                ),
                _sample(
                    ref="s5",
                    source="workflow",
                    captured_at=now - timedelta(days=1),
                ),
                _sample(
                    ref="s6",
                    source="chat",
                    captured_at=now - timedelta(days=10),
                    judged_score=0.9,
                    judge_status="judged",
                    judge_model="fake-judge",
                ),
                # discarded 样本不计入任何看板指标（采样量/完成率/分数/成本）。
                _sample(
                    ref="s-discarded",
                    source="chat",
                    captured_at=now - timedelta(hours=2),
                    judged_score=0.1,
                    judge_status="judged",
                    judge_cost_usd=9.0,
                    judge_model="fake-judge",
                    status="discarded",
                ),
            ]
            db.add_all(rows)
            await db.flush()
            s1 = rows[0]
            s2 = rows[1]
            db.add_all(
                [
                    EvalAnnotation(
                        organization_id=ORG,
                        dataset_id=dataset.id,
                        case_id=case.id,
                        sample_id=s1.id,
                        status="done",
                        score=5,
                        annotator_id=USER,
                    ),
                    EvalAnnotation(
                        organization_id=ORG,
                        dataset_id=dataset.id,
                        case_id=case2.id,
                        sample_id=s2.id,
                        status="done",
                        score=3,
                        annotator_id=USER,
                    ),
                ]
            )
            await db.commit()
            dataset_id = dataset.id
            other_dataset_id = other_dataset.id

        async with factory() as db:
            dash = await loop_service.online_dashboard(
                db, organization_id=ORG, window_days=7, now=now
            )
        assert dash["sampling"]["total"] == 5
        assert dash["sampling"]["discarded"] == 1
        assert dash["sampling"]["by_source"] == {
            "run": 0,
            "chat": 2,
            "agent": 1,
            "workflow": 1,
            "public_kb": 1,
        }
        assert dash["sampling"]["by_status"]["pending"] == 4
        assert dash["sampling"]["by_status"]["labeled"] == 1
        assert dash["completion"] == {
            "total": 5,
            "completed": 2,
            "completion_rate": 0.4,
            "judged": 2,
            "judged_rate": 0.4,
            "failed": 1,
            "skipped_budget": 1,
            "unjudged": 1,
            "labeled": 1,
            "promoted": 1,
        }
        assert dash["auto_scores"]["count"] == 2
        assert dash["auto_scores"]["avg"] == pytest.approx(0.65)
        assert dash["auto_scores"]["min"] == pytest.approx(0.5)
        assert dash["auto_scores"]["max"] == pytest.approx(0.8)
        assert dash["auto_scores"]["distribution"]["0.4-0.6"] == 1
        assert dash["auto_scores"]["distribution"]["0.8-1.0"] == 1
        assert dash["manual_scores"]["count"] == 2
        assert dash["manual_scores"]["avg"] == pytest.approx(4.0)
        assert dash["manual_scores"]["distribution"]["3"] == 1
        assert dash["manual_scores"]["distribution"]["5"] == 1
        assert dash["cost"]["total_usd"] == pytest.approx(0.003)
        assert dash["cost"]["by_source"] == {"chat": 0.002, "agent": 0.001}
        assert dash["judge"]["by_status"] == {
            "judged": 2,
            "failed": 1,
            "skipped_budget": 1,
            "unjudged": 1,
        }
        assert dash["judge"]["by_model"] == {"fake-judge": 2}
        assert SECRET_BODY not in json.dumps(dash, ensure_ascii=False)

        async with factory() as db:
            chat_only = await loop_service.online_dashboard(
                db, organization_id=ORG, window_days=7, source="chat", now=now
            )
        assert chat_only["sampling"]["total"] == 2
        assert chat_only["completion"]["judged"] == 1
        assert chat_only["cost"]["total_usd"] == pytest.approx(0.002)

        async with factory() as db:
            by_dataset = await loop_service.online_dashboard(
                db, organization_id=ORG, window_days=7, dataset_id=dataset_id, now=now
            )
        assert by_dataset["sampling"]["total"] == 2
        assert by_dataset["manual_scores"]["count"] == 2

        async with factory() as db:
            wider = await loop_service.online_dashboard(
                db, organization_id=ORG, window_days=30, now=now
            )
        assert wider["sampling"]["total"] == 6
        assert wider["auto_scores"]["count"] == 3
        assert wider["auto_scores"]["avg"] == pytest.approx(0.7333)

        async with factory() as db:
            with pytest.raises(NotFoundError):
                await loop_service.online_dashboard(
                    db, organization_id=ORG, dataset_id=other_dataset_id, now=now
                )
            with pytest.raises(ValidationError):
                await loop_service.online_dashboard(
                    db,
                    organization_id=ORG,
                    source="bogus",
                    now=now,  # type: ignore[arg-type]
                )
    finally:
        await engine.dispose()


async def _enable_alerts(
    factory,
    *,
    threshold: float = 0.1,
    min_samples: int = 2,
    window_hours: int = 24,
    baseline_hours: int = 168,
    metric: str = "auto_score",
):
    async with factory() as db:
        await eval_service.update_sampling_settings(
            db,
            organization_id=ORG,
            user_id=USER,
            changes={
                "enabled": True,
                "sample_rate": 1.0,
                "regression_alert_enabled": True,
                "regression_metric": metric,
                "regression_threshold": threshold,
                "regression_min_samples": min_samples,
                "regression_window_hours": window_hours,
                "regression_baseline_hours": baseline_hours,
            },
        )


async def _seed_judged(
    factory,
    *,
    refs: list[str],
    captured_at: datetime,
    score: float,
    source: str = "chat",
    status: str = "pending",
):
    async with factory() as db:
        for ref in refs:
            db.add(
                _sample(
                    ref=ref,
                    source=source,
                    captured_at=captured_at,
                    judged_score=score,
                    judge_status="judged",
                    judge_cost_usd=0.001,
                    judge_model="fake-judge",
                    status=status,
                )
            )
        await db.commit()


async def _counts(factory):
    async with factory() as db:
        alerts = int((await db.execute(select(func.count(EvalRegressionAlert.id)))).scalar_one())
        notifications = int((await db.execute(select(func.count(Notification.id)))).scalar_one())
        outbox = int((await db.execute(select(func.count(NotificationOutbox.id)))).scalar_one())
    return alerts, notifications, outbox


async def test_regression_alert_default_off_and_thresholds(tmp_path, monkeypatch):
    engine, factory = await _make_factory(tmp_path)
    audit_calls: list[dict] = []

    async def _audit(**kwargs):
        audit_calls.append(kwargs)

    monkeypatch.setattr(loop_service.audit_service_module.audit_service, "log_activity", _audit)
    try:
        now = datetime(2026, 2, 10, 12, 0, 0)
        await _seed_judged(
            factory, refs=["base-1", "base-2"], captured_at=now - timedelta(days=4), score=0.9
        )
        await _seed_judged(
            factory, refs=["cur-1", "cur-2"], captured_at=now - timedelta(hours=3), score=0.5
        )

        # 回归检查的 dataset 过滤必须校验组织归属（跨组织 404）。
        async with factory() as db:
            foreign = EvalDataset(
                organization_id=2,
                name="foreign",
                scope="org",
                owner_key="org",
                created_by=USER,
            )
            db.add(foreign)
            await db.commit()
            await db.refresh(foreign)
            foreign_id = foreign.id
        async with factory() as db:
            with pytest.raises(NotFoundError):
                await loop_service.evaluate_regression_alert(
                    db, organization_id=ORG, now=now, dataset_id=foreign_id
                )

        # 默认关闭：不告警、不写任何行。
        async with factory() as db:
            disabled = await loop_service.evaluate_regression_alert(
                db, organization_id=ORG, now=now
            )
        assert disabled["status"] == "disabled"
        assert await _counts(factory) == (0, 0, 0)

        # 阈值 0.9（实际下降 44%）/ 最少样本 5：均不触发。
        await _enable_alerts(factory, threshold=0.9)
        async with factory() as db:
            ok = await loop_service.evaluate_regression_alert(db, organization_id=ORG, now=now)
        assert ok["status"] == "ok"
        assert ok["alert_created"] is False

        await _enable_alerts(factory, threshold=0.1, min_samples=5)
        async with factory() as db:
            insufficient = await loop_service.evaluate_regression_alert(
                db, organization_id=ORG, now=now
            )
        assert insufficient["status"] == "insufficient_data"
        assert await _counts(factory) == (0, 0, 0)

        # 无基线：仅当前窗口样本。
        async with factory() as db:
            db.add(
                EvalSamplingSettings(
                    organization_id=2,
                    enabled=True,
                    sample_rate=1.0,
                    max_per_day=100,
                    retention_days=30,
                    source="any",
                    regression_alert_enabled=True,
                    regression_metric="auto_score",
                    regression_threshold=0.1,
                    regression_min_samples=1,
                    regression_window_hours=24,
                    regression_baseline_hours=24,
                )
            )
            db.add_all(
                [
                    _sample(
                        ref="o2-1",
                        source="chat",
                        captured_at=now - timedelta(hours=1),
                        judged_score=0.3,
                        judge_status="judged",
                        org=2,
                    )
                ]
            )
            await db.commit()
        async with factory() as db:
            no_baseline = await loop_service.evaluate_regression_alert(
                db, organization_id=2, now=now
            )
        assert no_baseline["status"] == "no_baseline"
        assert await _counts(factory) == (0, 0, 0)

        # 校验 settings 可配置 + 非法值拒绝。
        async with factory() as db:
            settings = await eval_service.get_sampling_settings(db, organization_id=ORG)
            assert settings["regression_alert_enabled"] is True
            assert settings["regression_metric"] == "auto_score"
            with pytest.raises(ValidationError):
                await eval_service.update_sampling_settings(
                    db, organization_id=ORG, user_id=USER, changes={"regression_metric": "bad"}
                )
            with pytest.raises(ValidationError):
                await eval_service.update_sampling_settings(
                    db, organization_id=ORG, user_id=USER, changes={"regression_threshold": 2.0}
                )
    finally:
        await engine.dispose()


async def test_regression_alert_triggers_dedupes_channels_and_audit_no_body(tmp_path, monkeypatch):
    engine, factory = await _make_factory(tmp_path)
    audit_calls: list[dict] = []

    async def _audit(**kwargs):
        audit_calls.append(kwargs)

    monkeypatch.setattr(loop_service.audit_service_module.audit_service, "log_activity", _audit)

    async def _no_delivery(db, row):
        return False

    monkeypatch.setattr(email_service, "_attempt_delivery", _no_delivery)
    try:
        now = datetime(2026, 2, 10, 12, 0, 0)
        await _enable_alerts(factory, threshold=0.1, min_samples=2)
        await _seed_judged(
            factory, refs=["base-1", "base-2"], captured_at=now - timedelta(days=4), score=0.9
        )
        await _seed_judged(
            factory, refs=["cur-1", "cur-2"], captured_at=now - timedelta(hours=3), score=0.5
        )
        # discarded 低分样本必须被排除在告警指标之外（否则 current 会被拉低）。
        await _seed_judged(
            factory,
            refs=["cur-discarded"],
            captured_at=now - timedelta(hours=2),
            score=0.0,
            status="discarded",
        )

        async with factory() as db:
            result = await loop_service.evaluate_regression_alert(db, organization_id=ORG, now=now)
        assert result["status"] == "alerted"
        assert result["alert_created"] is True
        assert result["current"] == pytest.approx(0.5)
        assert result["baseline"] == pytest.approx(0.9)
        assert result["drop_ratio"] == pytest.approx((0.9 - 0.5) / 0.9, abs=1e-5)
        assert result["sample_count"] == 2 and result["baseline_count"] == 2
        assert result["notified"] == 1
        assert result["emailed"] == 1
        assert await _counts(factory) == (1, 1, 1)

        async with factory() as db:
            row = (await db.execute(select(EvalRegressionAlert))).scalar_one()
            notify = (await db.execute(select(Notification))).scalar_one()
            outbox = (await db.execute(select(NotificationOutbox))).scalar_one()
        assert row.metric == "auto_score"
        assert row.window_start == datetime(2026, 2, 10, 0, 0, 0)
        assert row.window_end == datetime(2026, 2, 11, 0, 0, 0)
        assert row.threshold == pytest.approx(0.1)
        assert notify.user_id == USER
        assert "回归告警" in notify.title and "auto" not in notify.content  # 中文标签
        assert SECRET_BODY not in notify.content
        assert outbox.channel == "email" and outbox.recipient == "admin@example.com"
        assert outbox.payload.get("template") == "eval_regression_alert"
        decrypted = email_service.decrypt_outbox_payload(outbox.payload)
        assert "eval" in decrypted.get("subject", "").lower() or "评测" in decrypted.get(
            "subject", ""
        )
        assert SECRET_BODY not in json.dumps(decrypted, ensure_ascii=False)
        assert audit_calls, "触发告警应写审计"
        assert audit_calls[-1]["action"] == "eval_regression_alert"
        assert SECRET_BODY not in str(audit_calls[-1]["detail"])
        assert str(row.id) == audit_calls[-1]["target_id"]

        # 同窗口重复检查：deduped，不再新增告警/通知/outbox/审计。
        audit_before = len(audit_calls)
        async with factory() as db:
            deduped = await loop_service.evaluate_regression_alert(
                db, organization_id=ORG, now=now + timedelta(hours=1)
            )
        assert deduped["status"] == "deduped"
        assert deduped["alert_id"] == row.id
        assert await _counts(factory) == (1, 1, 1)
        assert len(audit_calls) == audit_before

        # 下一个时间桶：可再次告警（新窗口键）；标题含窗口起点避免站内通知 1 分钟去重吞并。
        await _seed_judged(
            factory,
            refs=["next-1", "next-2"],
            captured_at=now + timedelta(days=1, hours=-3),
            score=0.4,
        )
        async with factory() as db:
            second = await loop_service.evaluate_regression_alert(
                db, organization_id=ORG, now=now + timedelta(days=1)
            )
        assert second["status"] == "alerted"
        assert second["alert_id"] != row.id
        assert await _counts(factory) == (2, 2, 2)

        async with factory() as db:
            listed = await loop_service.list_regression_alerts(db, organization_id=ORG)
        assert listed["total"] == 2
        assert SECRET_BODY not in json.dumps(listed, ensure_ascii=False)
    finally:
        await engine.dispose()


async def test_regression_alert_scope_titles_email_pref_and_uncapped_total(tmp_path, monkeypatch):
    """作用域进入标题防 1 分钟去重吞并；预算邮件偏好生效；列表 total 不被 limit 截断。"""
    engine, factory = await _make_factory(tmp_path)
    audit_calls: list[dict] = []

    async def _audit(**kwargs):
        audit_calls.append(kwargs)

    monkeypatch.setattr(loop_service.audit_service_module.audit_service, "log_activity", _audit)

    async def _no_delivery(db, row):
        return False

    monkeypatch.setattr(email_service, "_attempt_delivery", _no_delivery)
    try:
        now = datetime(2026, 2, 10, 12, 0, 0)
        await _enable_alerts(factory, threshold=0.1, min_samples=1)
        async with factory() as db:
            # 组织预算邮件偏好关闭 → 评测告警邮件也抑制（站内通知照常）。
            db.add(OrganizationSettings(organization_id=ORG, email_notify_budget=False))
            await db.commit()
        await _seed_judged(
            factory,
            refs=["chat-base"],
            captured_at=now - timedelta(days=4),
            score=0.9,
            source="chat",
        )
        await _seed_judged(
            factory,
            refs=["agent-base"],
            captured_at=now - timedelta(days=4),
            score=0.9,
            source="agent",
        )
        await _seed_judged(
            factory,
            refs=["chat-cur"],
            captured_at=now - timedelta(hours=3),
            score=0.4,
            source="chat",
        )
        await _seed_judged(
            factory,
            refs=["agent-cur"],
            captured_at=now - timedelta(hours=3),
            score=0.4,
            source="agent",
        )

        async with factory() as db:
            first = await loop_service.evaluate_regression_alert(
                db, organization_id=ORG, now=now, source="chat"
            )
        assert first["status"] == "alerted"
        assert first["notified"] == 1 and first["emailed"] == 0
        async with factory() as db:
            second = await loop_service.evaluate_regression_alert(
                db, organization_id=ORG, now=now, source="agent"
            )
        assert second["status"] == "alerted"
        assert second["notified"] == 1 and second["emailed"] == 0
        # 同一分钟内两条告警都写通知（标题含来源作用域，互不吞并）；邮件被偏好抑制。
        assert await _counts(factory) == (2, 2, 0)
        async with factory() as db:
            rows = (
                (await db.execute(select(Notification).order_by(Notification.id))).scalars().all()
            )
            listed = await loop_service.list_regression_alerts(db, organization_id=ORG, limit=1)
        titles = [row.title for row in rows]
        assert len(titles) == 2 and titles[0] != titles[1]
        assert any("对话" in title for title in titles)
        assert any("Agent" in title for title in titles)
        assert all(SECRET_BODY not in title for title in titles)
        # 列表 items 受 limit 限制，但 total 为真实总数（不被 limit 截断）。
        assert len(listed["items"]) == 1
        assert listed["total"] == 2

        dataset_alert = EvalRegressionAlert(
            organization_id=ORG,
            metric="auto_score",
            source=None,
            dataset_id=5,
            window_start=now,
            window_end=now + timedelta(days=1),
            baseline_start=now - timedelta(days=1),
            baseline_end=now,
            current_value=0.4,
            baseline_value=0.9,
            drop_ratio=0.5,
            threshold=0.1,
            sample_count=2,
            baseline_count=2,
            dedupe_key="dataset-scope",
            status="created",
            created_at=now,
        )
        title, content = loop_service._alert_text(dataset_alert)
        assert "数据集 #5" in title and "全部来源" not in title
        assert SECRET_BODY not in title and SECRET_BODY not in content
        assert audit_calls
    finally:
        await engine.dispose()

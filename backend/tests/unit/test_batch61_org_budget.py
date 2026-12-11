"""批次六十一：组织预算阈值 / 告警 / 硬停（服务层）。

覆盖边界：
- 阈值边界 79 / 80 / 100 / 超 100（token 与成本两种口径）；
- 同组织同月同阈值同类型只告警一次（DB 唯一约束去重）；
- 跨月重置：上月用量/告警不影响本月；
- token 硬停 ORG_TOKEN_QUOTA_EXCEEDED / 成本硬停 ORG_COST_QUOTA_EXCEEDED；
- 超管旁路 + 分口径审计；审计失败不反噬；
- 告警派发/通知失败不阻断业务（含 metric 计数）；
- 无配置 = 不限制；读取失败 fail-open + metric；
- 跨组织隔离；接收人配置与组织管理员回退；
- 20k 行月度聚合 P95 < 300ms（复合索引查询路径）。

变异判别力：
- 去掉唯一约束/去重分支 → 去重用例红；
- 忽略成本配额 → 成本硬停用例红；
- 聚合漏 org 过滤 → 跨组织用例红；
- 超管旁路不审计 → 审计用例红；
- 告警异常向上抛 → 告警失败非阻断用例红。
"""

import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import func, insert, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401  # 注册全部表供 create_all
from app.core.database import Base
from app.exceptions import OrgCostQuotaExceededError, QuotaExceededError
from app.models.budget_alert import BudgetAlert
from app.models.notification import Notification
from app.models.organization import Organization, user_organization
from app.models.organization_settings import OrganizationSettings
from app.models.rbac import Role, user_organization_role_association
from app.models.token_usage import TokenUsageRecord
from app.models.user import User
from app.services import notification_service
from app.services.audit_service import audit_service
from app.services.organization_settings_service import (
    DEFAULT_BUDGET_WARNING_THRESHOLDS,
)
from app.services.organization_settings_service import (
    organization_settings_service as settings_service,
)

ORG = 1
OTHER_ORG = 2


@pytest.fixture
async def db():
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        session.add_all(
            [
                Organization(id=ORG, name="org-a", owner_id=1),
                Organization(id=OTHER_ORG, name="org-b", owner_id=2),
                User(
                    id=1,
                    username="admin-a",
                    email="admin-a@example.com",
                    hashed_password="x",
                    organization_id=ORG,
                    is_active=True,
                ),
                User(
                    id=2,
                    username="admin-b",
                    email="admin-b@example.com",
                    hashed_password="x",
                    organization_id=OTHER_ORG,
                    is_active=True,
                ),
            ]
        )
        await session.flush()
        admin_role = Role(name="OrgAdmin", description="组织管理员", is_system_role=False)
        session.add(admin_role)
        await session.flush()
        await session.execute(
            user_organization_role_association.insert(),
            [{"user_id": 1, "organization_id": ORG, "role_id": admin_role.id}],
        )
        await session.commit()
        yield session
    await engine.dispose()


def _user(uid: int = 1, *, superuser: bool = False):
    return SimpleNamespace(id=uid, is_superuser=superuser)


def _last_month_time() -> datetime:
    month_start = datetime.now(UTC).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    return month_start - timedelta(days=1)


async def _set_budget(
    db,
    organization_id: int = ORG,
    *,
    token_quota: int | None = None,
    cost_quota: float | None = None,
    thresholds: list[int] | None = None,
    enabled: bool | None = None,
    recipients: list[int] | None = None,
) -> OrganizationSettings:
    row = OrganizationSettings(
        organization_id=organization_id,
        monthly_token_quota=token_quota,
        monthly_cost_quota_usd=Decimal(str(cost_quota)) if cost_quota is not None else None,
        budget_warning_thresholds=thresholds,
        budget_alert_enabled=enabled,
        budget_alert_recipients=recipients,
    )
    db.add(row)
    await db.commit()
    # 批次六十七：模拟生产 settings 写路径的缓存失效。
    settings_service.invalidate_quota_cache(organization_id)
    return row


async def _add_usage(
    db,
    organization_id: int = ORG,
    *,
    tokens: int = 0,
    cost: float | None = None,
    user_id: int = 1,
    created_at: datetime | None = None,
) -> None:
    db.add(
        TokenUsageRecord(
            user_id=user_id,
            organization_id=organization_id,
            model="m",
            source="rag_chat",
            input_tokens=tokens,
            output_tokens=0,
            cost_usd=cost,
            created_at=created_at or datetime.now(UTC),
        )
    )
    await db.commit()
    # 批次六十七：模拟生产 usage 写路径的快照失效。
    settings_service.invalidate_quota_snapshot(organization_id)


async def _alerts(db) -> list[BudgetAlert]:
    return list((await db.execute(select(BudgetAlert).order_by(BudgetAlert.id))).scalars().all())


async def _notification_count(db, user_id: int = 1) -> int:
    return (
        await db.execute(select(func.count(Notification.id)).where(Notification.user_id == user_id))
    ).scalar_one()


# ── 阈值边界（token）───────────────────────────────────────────────────


async def test_token_threshold_boundaries_79_80_100_over(db):
    await _set_budget(db, token_quota=100, thresholds=[80, 100], recipients=[1])
    await _add_usage(db, tokens=79)
    await settings_service.ensure_monthly_quota(db, ORG, user=_user())
    assert await _alerts(db) == [], "79% 不得触发任何阈值"

    await _add_usage(db, tokens=1)  # 80/100 = 80%
    await settings_service.ensure_monthly_quota(db, ORG, user=_user())
    alerts = await _alerts(db)
    assert [(a.threshold, a.kind) for a in alerts] == [(80, "token")]
    assert await _notification_count(db) == 1

    await _add_usage(db, tokens=20)  # 100/100 = 100%
    with pytest.raises(QuotaExceededError) as excinfo:
        await settings_service.ensure_monthly_quota(db, ORG, user=_user())
    assert excinfo.value.error_code == "ORG_TOKEN_QUOTA_EXCEEDED"
    assert excinfo.value.detail["used"] == 100
    assert excinfo.value.detail["quota"] == 100
    assert datetime.fromisoformat(excinfo.value.detail["reset_at"]) > datetime.now(UTC)
    alerts = await _alerts(db)
    assert sorted((a.threshold, a.kind) for a in alerts) == [(80, "token"), (100, "token")]
    assert await _notification_count(db) == 2, "每个阈值各一条通知"

    await _add_usage(db, tokens=50)  # 超过 100%
    with pytest.raises(QuotaExceededError):
        await settings_service.ensure_monthly_quota(db, ORG, user=_user())
    assert len(await _alerts(db)) == 2, "去重：同阈值同月只落一次"
    assert await _notification_count(db) == 2


# ── 阈值边界（成本）───────────────────────────────────────────────────


async def test_cost_threshold_boundaries_79_80_100_over(db):
    await _set_budget(db, cost_quota=100.0, thresholds=[80, 100], recipients=[1])
    await _add_usage(db, cost=79.0)
    await settings_service.ensure_monthly_quota(db, ORG, user=_user())
    assert await _alerts(db) == []

    await _add_usage(db, cost=1.0)  # 80%
    await settings_service.ensure_monthly_quota(db, ORG, user=_user())
    alerts = await _alerts(db)
    assert [(a.threshold, a.kind) for a in alerts] == [(80, "cost")]
    assert await _notification_count(db) == 1

    await _add_usage(db, cost=20.0)  # 100%
    with pytest.raises(OrgCostQuotaExceededError) as excinfo:
        await settings_service.ensure_monthly_quota(db, ORG, user=_user())
    assert excinfo.value.error_code == "ORG_COST_QUOTA_EXCEEDED"
    assert excinfo.value.status_code == 429
    assert excinfo.value.detail["used"] == pytest.approx(100.0)
    assert excinfo.value.detail["quota"] == pytest.approx(100.0)
    assert datetime.fromisoformat(excinfo.value.detail["reset_at"]) > datetime.now(UTC)
    alerts = await _alerts(db)
    assert sorted((a.threshold, a.kind) for a in alerts) == [(80, "cost"), (100, "cost")]
    assert await _notification_count(db) == 2

    await _add_usage(db, cost=50.0)  # 150%
    with pytest.raises(OrgCostQuotaExceededError):
        await settings_service.ensure_monthly_quota(db, ORG, user=_user())
    assert len(await _alerts(db)) == 2
    assert await _notification_count(db) == 2


async def test_cost_quota_enforced_even_when_token_usage_low(db):
    """成本硬停不得因 token 未超限而被忽略。"""
    await _set_budget(db, token_quota=10_000, cost_quota=100.0)
    await _add_usage(db, tokens=10, cost=150.0)
    with pytest.raises(OrgCostQuotaExceededError):
        await settings_service.ensure_monthly_quota(db, ORG, user=_user())


async def test_token_quota_enforced_even_when_cost_usage_low(db):
    await _set_budget(db, token_quota=100, cost_quota=10_000.0)
    await _add_usage(db, tokens=150, cost=0.5)
    with pytest.raises(QuotaExceededError) as excinfo:
        await settings_service.ensure_monthly_quota(db, ORG, user=_user())
    assert excinfo.value.error_code == "ORG_TOKEN_QUOTA_EXCEEDED"


# ── 去重 / 跨月 ─────────────────────────────────────────────────────────


async def test_dedupe_same_month_threshold_kind(db, monkeypatch):
    await _set_budget(db, token_quota=100, thresholds=[80], recipients=[1])
    await _add_usage(db, tokens=80)
    attempts: list[int] = []

    async def _record(db_session, user_id, *, title, content, **kwargs):
        # 不用 notification_service 的 1 分钟 title 去重，否则会掩盖告警层的
        # 重复派发（本用例要断言的是 budget_alerts 唯一约束这一层）。
        attempts.append(user_id)
        db_session.add(Notification(user_id=user_id, title=title, content=content, type="system"))
        await db_session.commit()

    monkeypatch.setattr(notification_service, "create_notification", _record)
    for _ in range(3):
        await settings_service.ensure_monthly_quota(db, ORG, user=_user())
    assert len(await _alerts(db)) == 1, "同 (org, period, threshold, kind) 只落一行"
    assert len(attempts) == 1, "去重后不得重复通知"


async def test_cross_month_usage_and_alert_isolation(db):
    """上月用量不计入本月；上月同阈值告警不抑制本月告警。"""
    previous_period = (datetime.now(UTC).replace(day=1) - timedelta(days=1)).strftime("%Y-%m")
    db.add(
        BudgetAlert(
            organization_id=ORG,
            period=previous_period,
            threshold=80,
            kind="token",
            status="created",
            used_value=Decimal("80"),
            quota_value=Decimal("100"),
        )
    )
    await db.commit()

    await _set_budget(db, token_quota=100, thresholds=[80], recipients=[1])
    await _add_usage(db, tokens=1000, created_at=_last_month_time())  # 上月
    await _add_usage(db, tokens=79)  # 本月
    await settings_service.ensure_monthly_quota(db, ORG, user=_user())
    assert len(await _alerts(db)) == 1, "上月告警存在，本月 79% 不得新增"

    await _add_usage(db, tokens=1)  # 本月 80%
    await settings_service.ensure_monthly_quota(db, ORG, user=_user())
    alerts = await _alerts(db)
    assert len(alerts) == 2, "跨月后同阈值必须重新告警（去重键含 period）"
    assert {a.period for a in alerts} == {previous_period, settings_service._current_period_utc()}


# ── 超管旁路 + 审计 ─────────────────────────────────────────────────────


async def test_superuser_bypass_both_quotas_audited(db, monkeypatch):
    await _set_budget(db, token_quota=100, cost_quota=100.0)
    await _add_usage(db, tokens=150, cost=150.0)
    calls: list[dict] = []

    async def _capture(user_id, action, **kwargs):
        calls.append({"user_id": user_id, "action": action, **kwargs})

    monkeypatch.setattr(audit_service, "log_activity", _capture)

    await settings_service.ensure_monthly_quota(db, ORG, user=_user(7, superuser=True))

    actions = [call["action"] for call in calls]
    assert actions == ["org_token_quota_bypass", "org_cost_quota_bypass"]
    assert all(call["target_id"] == str(ORG) for call in calls)
    assert all(call["user_id"] == 7 for call in calls)
    assert '"kind": "token"' in calls[0]["detail"]
    assert '"kind": "cost"' in calls[1]["detail"]


async def test_regular_member_not_bypassed(db, monkeypatch):
    await _set_budget(db, token_quota=100)
    await _add_usage(db, tokens=150)
    calls: list[dict] = []

    async def _capture(*args, **kwargs):
        calls.append(kwargs)

    monkeypatch.setattr(audit_service, "log_activity", _capture)
    with pytest.raises(QuotaExceededError):
        await settings_service.ensure_monthly_quota(db, ORG, user=_user(7, superuser=False))
    assert calls == []


async def test_superuser_audit_failure_does_not_break_request(db, monkeypatch, caplog):
    await _set_budget(db, token_quota=100, cost_quota=100.0)
    await _add_usage(db, tokens=150, cost=150.0)

    async def _boom(*args, **kwargs):
        raise RuntimeError("audit db down")

    monkeypatch.setattr(audit_service, "log_activity", _boom)
    await settings_service.ensure_monthly_quota(db, ORG, user=_user(7, superuser=True))
    assert any("审计写入失败" in record.message for record in caplog.records)


# ── 告警失败不阻断业务 / 无配置 / fail-open ────────────────────────────


async def test_alert_dispatch_failure_does_not_block_business(db, monkeypatch, caplog):
    import app.services.organization_settings_service as oss

    class _Counter:
        def __init__(self):
            self.count = 0

        def inc(self):
            self.count += 1

    counter = _Counter()
    monkeypatch.setattr(oss, "BUDGET_ALERT_DISPATCH_FAILURES", counter)

    async def _boom(*args, **kwargs):
        raise RuntimeError("alert db down")

    monkeypatch.setattr(settings_service, "dispatch_budget_alerts", _boom)
    await _set_budget(db, token_quota=100)
    await _add_usage(db, tokens=80)
    await settings_service.ensure_monthly_quota(db, ORG, user=_user())
    assert counter.count == 1
    assert any("告警派发失败" in record.message for record in caplog.records)

    # 硬停语义不受告警故障影响：超限照常 429。
    await _add_usage(db, tokens=30)
    with pytest.raises(QuotaExceededError):
        await settings_service.ensure_monthly_quota(db, ORG, user=_user())
    assert counter.count == 2


async def test_notification_failure_does_not_block_business(db, monkeypatch):
    await _set_budget(db, token_quota=100, thresholds=[80], recipients=[1])
    await _add_usage(db, tokens=80)

    async def _boom(*args, **kwargs):
        raise RuntimeError("notification db down")

    monkeypatch.setattr(notification_service, "create_notification", _boom)
    # 不抛出 = 告警失败不阻断；告警行仍应落库（便于下次去重）。
    await settings_service.ensure_monthly_quota(db, ORG, user=_user())
    assert len(await _alerts(db)) == 1


async def test_no_config_is_unlimited(db, monkeypatch):
    dispatch = AsyncMock()
    monkeypatch.setattr(settings_service, "dispatch_budget_alerts", dispatch)
    await _set_budget(db)  # 全部 NULL
    await _add_usage(db, tokens=10_000_000, cost=1_000_000.0)
    await settings_service.ensure_monthly_quota(db, ORG, user=_user())
    dispatch.assert_not_awaited()
    assert await _alerts(db) == []


async def test_read_failure_fails_open_with_metric(monkeypatch, caplog):
    import app.services.organization_settings_service as oss

    class _Counter:
        def __init__(self):
            self.count = 0

        def inc(self):
            self.count += 1

    counter = _Counter()
    monkeypatch.setattr(oss, "BUDGET_POLICY_READ_FAILURES", counter)
    broken = SimpleNamespace(execute=AsyncMock(side_effect=RuntimeError("settings db down")))
    await settings_service.ensure_monthly_quota(broken, ORG, user=_user())
    assert counter.count == 1
    assert any("fail-open" in record.message for record in caplog.records)


# ── 跨组织隔离 / 接收人 ─────────────────────────────────────────────────


async def test_cross_org_cost_aggregation_isolation(db):
    await _set_budget(db, organization_id=ORG, cost_quota=100.0)
    await _set_budget(db, organization_id=OTHER_ORG, cost_quota=100.0)
    await _add_usage(db, organization_id=ORG, cost=150.0, user_id=1)
    await _add_usage(db, organization_id=OTHER_ORG, cost=10.0, user_id=2)

    with pytest.raises(OrgCostQuotaExceededError):
        await settings_service.ensure_monthly_quota(db, ORG, user=_user(1))
    # 若聚合漏 org 过滤，org 2 会看到 160 > 100 而被误拦。
    await settings_service.ensure_monthly_quota(db, OTHER_ORG, user=_user(2))


async def test_multi_org_admin_gets_distinct_alerts_per_org(db, monkeypatch):
    """同一管理员属于两个组织时，两组织的同阈值告警不得被通知去重吞掉。"""
    await db.execute(
        user_organization.insert(),
        [{"user_id": 1, "organization_id": OTHER_ORG}],
    )
    await db.commit()
    await _set_budget(db, organization_id=ORG, token_quota=100, thresholds=[80], recipients=[1])
    await _set_budget(
        db, organization_id=OTHER_ORG, token_quota=100, thresholds=[80], recipients=[1]
    )
    await _add_usage(db, organization_id=ORG, tokens=80, user_id=1)
    await _add_usage(db, organization_id=OTHER_ORG, tokens=80, user_id=2)

    await settings_service.ensure_monthly_quota(db, ORG, user=_user(1))
    await settings_service.ensure_monthly_quota(db, OTHER_ORG, user=_user(1))

    rows = (
        (
            await db.execute(
                select(Notification).where(Notification.user_id == 1).order_by(Notification.id)
            )
        )
        .scalars()
        .all()
    )
    assert len(rows) == 2, "两个组织各一条通知（标题含 org，通知层去重不得合并）"
    titles = [row.title for row in rows]
    assert any(str(ORG) in title for title in titles)
    assert any(str(OTHER_ORG) in title for title in titles)


async def test_existing_alert_skips_insert_attempts_on_later_requests(db, monkeypatch):
    """已有告警后不得每个请求都尝试 INSERT（先读后写）。"""
    await _set_budget(db, token_quota=100, thresholds=[80], recipients=[1])
    await _add_usage(db, tokens=80)
    await settings_service.ensure_monthly_quota(db, ORG, user=_user())
    assert len(await _alerts(db)) == 1

    calls: list[int] = []
    original = settings_service._create_budget_alert

    async def _spy(*args, **kwargs):
        calls.append(1)
        return await original(*args, **kwargs)

    monkeypatch.setattr(settings_service, "_create_budget_alert", _spy)
    for _ in range(3):
        await settings_service.ensure_monthly_quota(db, ORG, user=_user())
    assert calls == [], "同月已告警的阈值不得再触发写尝试"


async def test_no_org_context_uses_explicit_policy_metric(monkeypatch):
    import app.services.organization_settings_service as oss

    class _Counter:
        def __init__(self):
            self.count = 0

        def inc(self):
            self.count += 1

    counter = _Counter()
    monkeypatch.setattr(oss, "BUDGET_NO_ORG_CONTEXT_TOTAL", counter)
    await settings_service.ensure_monthly_quota(SimpleNamespace(), None, user=_user())
    assert counter.count == 1


async def test_alert_recipients_fallback_to_org_admin(db):
    await _set_budget(db, token_quota=100, thresholds=[80])  # recipients=None
    await _add_usage(db, tokens=80)
    await settings_service.ensure_monthly_quota(db, ORG, user=_user())
    assert await _notification_count(db, user_id=1) == 1, "默认通知组织管理员"
    assert await _notification_count(db, user_id=2) == 0, "不得跨组织通知"


async def test_configured_recipient_must_belong_to_org(db):
    """配置的跨组织 user id 必须被过滤，回退到本组织管理员。"""
    await _set_budget(db, token_quota=100, thresholds=[80], recipients=[2])
    await _add_usage(db, tokens=80)
    await settings_service.ensure_monthly_quota(db, ORG, user=_user())
    assert await _notification_count(db, user_id=1) == 1
    assert await _notification_count(db, user_id=2) == 0


async def test_configured_recipient_receives_alert(db):
    await _set_budget(db, token_quota=100, thresholds=[80], recipients=[1])
    await _add_usage(db, tokens=80)
    await settings_service.ensure_monthly_quota(db, ORG, user=_user())
    assert await _notification_count(db, user_id=1) == 1


# ── 配置解析 / 关闭 / 可配置阈值 ────────────────────────────────────────


async def test_alert_disabled_suppresses_alerts(db):
    await _set_budget(db, token_quota=100, thresholds=[80], enabled=False)
    await _add_usage(db, tokens=80)
    await settings_service.ensure_monthly_quota(db, ORG, user=_user())
    assert await _alerts(db) == []
    assert await _notification_count(db) == 0


async def test_thresholds_are_configurable(db):
    await _set_budget(db, token_quota=100, thresholds=[50])
    await _add_usage(db, tokens=50)
    await settings_service.ensure_monthly_quota(db, ORG, user=_user())
    alerts = await _alerts(db)
    assert [a.threshold for a in alerts] == [50], "只触发配置的阈值；默认 80/100 不生效"


def test_threshold_and_recipient_parsing():
    assert settings_service.parse_budget_warning_thresholds(None) == list(
        DEFAULT_BUDGET_WARNING_THRESHOLDS
    )
    assert settings_service.parse_budget_warning_thresholds([]) == []
    assert settings_service.parse_budget_warning_thresholds([100, 80, 80, 0, 101, "x", True]) == [
        80,
        100,
    ]
    assert settings_service.parse_budget_warning_thresholds('["80", 90]') == [90]
    assert settings_service.parse_budget_warning_thresholds("not-json") == list(
        DEFAULT_BUDGET_WARNING_THRESHOLDS
    )
    assert settings_service.parse_budget_alert_recipients(None) is None
    assert settings_service.parse_budget_alert_recipients([2, 2, 0, -1, "x", True]) == [2]
    assert settings_service.parse_budget_alert_recipients([]) is None


def test_current_period_format():
    period = settings_service._current_period_utc(datetime(2026, 3, 9, 23, 59, tzinfo=UTC))
    assert period == "2026-03"


def test_usage_percent_helper():
    assert settings_service.usage_percent(50, 100) == 50.0
    assert settings_service.usage_percent(0, 0) == 100.0
    assert settings_service.usage_percent(10, None) is None
    assert settings_service.usage_percent(Decimal("0.5"), Decimal("2")) == 25.0


# ── 性能：20k 行月度聚合 P95 ────────────────────────────────────────────


async def test_monthly_aggregation_20k_rows_p95_under_300ms(db):
    now = datetime.now(UTC)
    rows = [
        {
            "user_id": 1,
            "organization_id": ORG,
            "model": "m",
            "source": "rag_chat",
            "input_tokens": 10,
            "output_tokens": 5,
            "cost_usd": 0.0001,
            "created_at": now,
        }
        for _ in range(20_000)
    ]
    await db.execute(insert(TokenUsageRecord), rows)
    await db.commit()

    durations: list[float] = []
    for _ in range(25):
        started = time.perf_counter()
        summary = await settings_service.get_monthly_usage_summary(db, ORG)
        durations.append(time.perf_counter() - started)
    assert summary.tokens == 300_000
    assert float(summary.cost_usd) == pytest.approx(2.0)

    durations.sort()
    # 25 个样本的 P95（第 24 个，1-based）
    p95 = durations[23]
    assert p95 < 0.3, f"20k 行月度聚合 P95={p95 * 1000:.1f}ms，必须 <300ms"

    durations.sort()
    # 25 个样本的 P95（第 24 个，1-based）
    p95 = durations[23]
    assert p95 < 0.3, f"20k 行月度聚合 P95={p95 * 1000:.1f}ms，必须 <300ms"

    # 查询计划只要求命中索引（org 单列或复合索引均可）；未命中则说明退化为全表扫描。
    raw_plan = " ".join(
        str(row)
        for row in (
            await db.execute(
                text(
                    "EXPLAIN QUERY PLAN SELECT SUM(input_tokens + output_tokens), "
                    "SUM(cost_usd) FROM token_usage_records "
                    "WHERE organization_id = :org AND created_at >= :start"
                ),
                {"org": ORG, "start": settings_service._month_start_utc()},
            )
        ).all()
    )
    assert "INDEX" in raw_plan.upper(), f"月度聚合必须走索引，实际计划: {raw_plan}"

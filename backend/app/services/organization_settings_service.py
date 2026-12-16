"""组织设置服务（B4 / D5）。

单一职责：把「组织覆盖值 → 生效值」的解析集中在一处，避免每个消费点各写
一套 NULL 回退逻辑。所有读取方法都接受 ``organization_id=None``（无组织上下文）
并回退默认值——与 A2 的 fail-closed 边界一致：调用方必须先解析出组织，这里
只负责取值，不替调用方猜归属。

平台默认值的单一真源：
- Provider / 模型：跟随进程级 Settings（ENABLE_LOCAL_LLM 时取本地模型）；
- 检索 top_k：跟随 settings.TOP_K_RESULTS（搜索层默认 10；聊天层未设置时
  由调用方传入自己的既有默认 8 / 5，见 ``resolve_retrieval_top_k`` 的 fallback）；
- 隐私：默认允许（保持既有 privacyMode 默认 True 的行为）；
- 配额：默认 NULL（不限额）；工具白名单：默认 NULL（不限制）。

本期真实消费点：检索 top_k（知识库搜索 + RAG 聊天）、隐私策略（聊天）、
默认模型（RAG 聊天）；**月度 token 配额与工具白名单的强制执行**由本服务
（批次十四 C4 运行策略）承接：配额在各 LLM 入口开流前检查（超管旁路并
审计），白名单经 ``AgentConfig.tool_whitelist`` 注入 schema 与执行层。
"""

import asyncio
import json
import logging
import math
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Callable

from sqlalchemy import distinct, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.prometheus import (
    BUDGET_ALERT_COMMIT_FAILURES,
    BUDGET_ALERT_DISPATCH_FAILURES,
    BUDGET_ALERT_NOTIFY_FAILURES,
    BUDGET_NO_ORG_CONTEXT_TOTAL,
    BUDGET_POLICY_READ_FAILURES,
)
from app.exceptions import OrgCostQuotaExceededError, QuotaExceededError
from app.models.budget_alert import BudgetAlert
from app.models.organization import Organization, user_organization
from app.models.organization_settings import OrganizationSettings
from app.models.rbac import (
    ORG_ADMIN_ROLE_NAME,
    Role,
    user_organization_role_association,
)
from app.models.token_usage import TokenUsageRecord
from app.models.user import User
from app.services import email_service, notification_service
from app.services.audit_service import audit_service

logger = logging.getLogger(__name__)


def _quota_bypass_allowed(user: Any, organization_id: int | None) -> bool:
    """超管配额旁路：未绑定平台超管全局有效；组织绑定超管 Key 仅在绑定组织内。

    superuser-in-bound-org 语义保留（绑定组织内仍按显式超管旁路并写审计），
    但绑定 Key 绝不能对其它组织跳过配额硬停。
    """
    if user is None or not bool(getattr(user, "is_superuser", False)):
        return False
    from app.core.security import (
        coerce_org_id,
        get_bound_api_key_org_id,
        is_platform_admin_unbound,
    )

    if is_platform_admin_unbound(user):
        return True
    bound_org_id = get_bound_api_key_org_id(user)
    target_org_id = coerce_org_id(organization_id)
    return (
        bound_org_id is not None
        and target_org_id is not None
        and int(target_org_id) == int(bound_org_id)
    )


# 批次六十一：入口级预算检查（短会话封装）的最长等待。管理面策略库/连接池
# 抖动不得把 worker 启动或请求入口拖住；超时按 fail-open + metric 处理。
QUOTA_CHECK_TIMEOUT_SECONDS = 3.0

# 批次六十一：默认预算告警阈值（配额百分比）。NULL = 使用该默认值；
# 显式 [] = 不产生阈值告警（告警开关另有一层）。
DEFAULT_BUDGET_WARNING_THRESHOLDS: tuple[int, ...] = (80, 100)

# 批次六十七 P1：入口预算检查快照缓存。
# 审计实测：每次 LLM/变体调用都做 settings SELECT + 月度 SUM + 告警键查询，
# 20k 行时 200 次 playground 调用至少 4.4s 串行闸门时间。快照把「配额值 +
# 本月用量 + 告警策略」缓存 QUOTA_SNAPSHOT_TTL_SECONDS，写路径（settings 更新、
# token usage 落库）显式失效；告警键另以 60s TTL 缓存。TTL 是跨进程/带外写入
# 的上界（v1 本就不预扣，并发允许短暂超限）；单进程内写后立即失效。
QUOTA_SNAPSHOT_TTL_SECONDS = 2.0
QUOTA_ALERT_KEYS_TTL_SECONDS = 60.0


@dataclass(frozen=True)
class MonthlyUsage:
    """组织本月聚合用量（token 数 / 成本 USD）——配额判定与展示共用。"""

    tokens: int
    cost_usd: Decimal


@dataclass(frozen=True)
class BudgetAlertPolicy:
    """快照中的告警策略字段（属性名与 OrganizationSettings 列一致）。"""

    budget_alert_enabled: Any = None
    budget_warning_thresholds: Any = None
    budget_alert_recipients: Any = None


@dataclass(frozen=True)
class QuotaSnapshot:
    """一次预算检查所需的全部只读数据（settings + 本月聚合 + 告警策略）。"""

    expires_at: float
    token_quota: int | None
    cost_quota: Decimal | None
    usage: MonthlyUsage
    policy: BudgetAlertPolicy | None


# 进程内缓存（服务是模块级单例；测试通过 reset_quota_caches 隔离）。
_QUOTA_SNAPSHOTS: dict[int, QuotaSnapshot] = {}
_QUOTA_LOCKS: dict[int, asyncio.Lock] = {}
_ALERT_KEYS_CACHE: dict[tuple[int, str], tuple[float, frozenset[tuple[str, int]]]] = {}
# 失效代次：刷新在途期间发生的失效必须让本次刷新作废（不能把旧用量写回缓存）。
_QUOTA_GENERATIONS: dict[int, int] = {}
_QUOTA_REFRESH_ATTEMPTS = 3


def _bump_quota_generation(organization_id: int) -> None:
    _QUOTA_GENERATIONS[organization_id] = _QUOTA_GENERATIONS.get(organization_id, 0) + 1


def invalidate_quota_snapshot(organization_id: int | None) -> None:
    """用量写入后失效快照（settings/告警策略不变）。"""
    if organization_id is None:
        return
    org_id = int(organization_id)
    _QUOTA_SNAPSHOTS.pop(org_id, None)
    _bump_quota_generation(org_id)


def invalidate_quota_cache(organization_id: int | None = None) -> None:
    """settings 写入后失效快照 + 该组织的告警键缓存。"""
    if organization_id is None:
        _QUOTA_SNAPSHOTS.clear()
        _ALERT_KEYS_CACHE.clear()
        for org_id in list(_QUOTA_GENERATIONS):
            _bump_quota_generation(org_id)
        return
    org_id = int(organization_id)
    _QUOTA_SNAPSHOTS.pop(org_id, None)
    _bump_quota_generation(org_id)
    for key in [k for k in _ALERT_KEYS_CACHE if k[0] == org_id]:
        _ALERT_KEYS_CACHE.pop(key, None)


def apply_usage_delta(
    organization_id: int | None, *, tokens: int, cost_usd: Decimal | float | int
) -> None:
    """把一次已提交的用量写入并入缓存快照（替代每次写都整体失效）。

    游乐园 200 次调用 = 200 次闸门 + 200 次记账。若每次记账都失效快照，
    下一次闸门又做 settings SELECT + 月度 SUM（400 次 SELECT）。这里原地累加
    token/成本，保持硬停基于最新用量；没有可复用快照时只推进代次（让在途
    刷新作废），下一次检查从 DB 读全量。

    幂等边界（P3）：调用方必须保证**每条已提交记录只调用一次**；重复调用会
    重复累加内存快照。`record_token_usage` 每次成功 commit 后调用一次且不重试；
    数据库 SUM 始终是权威值，TTL 到期后的刷新会覆盖任何内存偏差。
    """
    if organization_id is None:
        return
    org_id = int(organization_id)
    snapshot = _QUOTA_SNAPSHOTS.get(org_id)
    now = time.monotonic()
    if snapshot is None or snapshot.expires_at <= now:
        # 没有可增量更新的快照：只保证在途刷新不能把旧值写回。
        _bump_quota_generation(org_id)
        return
    cost = _as_decimal_scalar(cost_usd) or Decimal("0")
    updated_usage = MonthlyUsage(
        tokens=max(0, snapshot.usage.tokens + max(0, int(tokens))),
        cost_usd=max(Decimal("0"), snapshot.usage.cost_usd + max(Decimal("0"), cost)),
    )
    _QUOTA_SNAPSHOTS[org_id] = QuotaSnapshot(
        expires_at=snapshot.expires_at,
        token_quota=snapshot.token_quota,
        cost_quota=snapshot.cost_quota,
        usage=updated_usage,
        policy=snapshot.policy,
    )


def reset_quota_caches() -> None:
    """测试隔离：清空所有进程内预算缓存与锁。"""
    _QUOTA_SNAPSHOTS.clear()
    _QUOTA_LOCKS.clear()
    _ALERT_KEYS_CACHE.clear()
    _QUOTA_GENERATIONS.clear()


def _remember_budget_alert_key(
    organization_id: int, period: str, kind: str, threshold: int
) -> None:
    """把刚写入/确认存在的告警键并入 TTL 缓存（唯一约束仍是最终真源）。"""
    cache_key = (int(organization_id), str(period))
    cached = _ALERT_KEYS_CACHE.get(cache_key)
    now = time.monotonic()
    if cached is not None and cached[0] > now:
        _ALERT_KEYS_CACHE[cache_key] = (
            cached[0],
            frozenset(set(cached[1]) | {(str(kind), int(threshold))}),
        )


def _as_integer_scalar(value: Any) -> int | None:
    """DB 标量 → int；只接受真实 int 或**整数值 Decimal**。

    MySQL 的 ``SUM()`` / ``COALESCE(SUM(), 0)`` 经 aiomysql 返回 ``Decimal``
    （本机 MySQL 8 实测），SQLite 返回 int——两者都必须参与配额判定，否则生产
    配额永不触发。bool / float / 非整数 Decimal / 其它类型一律返回 ``None``，
    由调用方按读取失败（fail-open + warning）处理；绝不 ``int(value)`` 静默
    转换任意类型。
    """
    if type(value) is int:
        return value
    if isinstance(value, Decimal):
        if not value.is_finite():
            return None
        if value != value.to_integral_value():
            return None
        return int(value)
    return None


def _as_decimal_scalar(value: Any) -> Decimal | None:
    """DB 标量 → 有限 Decimal（成本/金额口径的值级闸门）。

    接受真实 int、有限 float、有限 Decimal；bool / 非有限值 / 其它类型
    一律返回 ``None``，由调用方按读取失败（fail-open + metric）处理。
    float 经 ``str()`` 转 Decimal，避免二进制表示误差进入配额比较。
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        return value if value.is_finite() else None
    if isinstance(value, int):
        return Decimal(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            return None
        return Decimal(str(value))
    return None


@dataclass(frozen=True)
class SettingSpec:
    """一个设定项的元数据（管理端「生效值 / 来源 / 是否需重启」的数据源）。"""

    key: str
    default: Callable[[], Any]
    requires_restart: bool


def _platform_provider() -> str:
    return "local" if settings.ENABLE_LOCAL_LLM else "deepseek"


def _platform_model() -> str:
    return settings.LOCAL_LLM_MODEL if settings.ENABLE_LOCAL_LLM else settings.DEEPSEEK_MODEL


SETTING_SPECS: dict[str, SettingSpec] = {
    "default_provider": SettingSpec("default_provider", _platform_provider, True),
    # 默认模型按请求读取并透传给 LLM 调用，无需重启。
    "default_model": SettingSpec("default_model", _platform_model, False),
    "retrieval_top_k": SettingSpec("retrieval_top_k", lambda: settings.TOP_K_RESULTS, False),
    "allow_privacy_mode": SettingSpec("allow_privacy_mode", lambda: True, False),
    "monthly_token_quota": SettingSpec("monthly_token_quota", lambda: None, False),
    "monthly_cost_quota_usd": SettingSpec("monthly_cost_quota_usd", lambda: None, False),
    "budget_warning_thresholds": SettingSpec(
        "budget_warning_thresholds", lambda: list(DEFAULT_BUDGET_WARNING_THRESHOLDS), False
    ),
    "budget_alert_enabled": SettingSpec("budget_alert_enabled", lambda: True, False),
    "budget_alert_recipients": SettingSpec("budget_alert_recipients", lambda: None, False),
    "tool_whitelist": SettingSpec("tool_whitelist", lambda: None, False),
    "skill_scripts_enabled": SettingSpec("skill_scripts_enabled", lambda: False, False),
    # 批次七十八：组织级 MFA 强制与审批/预算邮件开关。
    "require_mfa": SettingSpec("require_mfa", lambda: False, False),
    "email_notify_approval": SettingSpec("email_notify_approval", lambda: True, False),
    "email_notify_budget": SettingSpec("email_notify_budget", lambda: True, False),
}


@dataclass(frozen=True)
class RuntimePolicy:
    """一次请求内需要的一组运行策略（单次查询解析，避免多次回表）。"""

    retrieval_top_k: int | None
    allow_privacy_mode: bool
    default_model: str


class OrganizationSettingsService:
    # ── 读取 ──────────────────────────────────────────────────────────

    def invalidate_quota_cache(self, organization_id: int | None = None) -> None:
        """settings 写入后的缓存失效（实例方法便于测试/调用方使用）。"""
        invalidate_quota_cache(organization_id)

    def invalidate_quota_snapshot(self, organization_id: int | None = None) -> None:
        """用量写入后的快照失效。"""
        invalidate_quota_snapshot(organization_id)

    def reset_quota_cache(self) -> None:
        """清空全部进程内预算缓存（测试隔离）。"""
        reset_quota_caches()

    def apply_usage_delta(
        self, organization_id: int | None, *, tokens: int, cost_usd: Decimal | float | int
    ) -> None:
        """已提交用量写入 → 增量更新缓存快照（不整体失效）。"""
        apply_usage_delta(organization_id, tokens=tokens, cost_usd=cost_usd)

    async def get_row(
        self, db: AsyncSession, organization_id: int | None
    ) -> OrganizationSettings | None:
        if organization_id is None:
            return None
        stmt = select(OrganizationSettings).where(
            OrganizationSettings.organization_id == int(organization_id)
        )
        return (await db.execute(stmt)).scalars().first()

    async def get_effective_settings(
        self, db: AsyncSession, organization_id: int | None
    ) -> dict[str, dict[str, Any]]:
        """返回每个设定项的 ``{value, source, requires_restart}``。

        ``source`` 只有两个取值：``organization``（组织覆盖）与 ``default``
        （平台默认）。显式写入的 False / 0 / [] 都算组织覆盖。
        """
        row = await self.get_row(db, organization_id)
        out: dict[str, dict[str, Any]] = {}
        for key, spec in SETTING_SPECS.items():
            raw = getattr(row, key, None) if row is not None else None
            if key == "tool_whitelist":
                value = self.parse_tool_whitelist(raw)
            elif key == "budget_warning_thresholds":
                value = (
                    self.parse_budget_warning_thresholds(raw) if raw is not None else spec.default()
                )
            elif key == "budget_alert_recipients":
                value = self.parse_budget_alert_recipients(raw)
            else:
                value = raw if raw is not None else spec.default()
            if isinstance(value, Decimal):
                value = float(value)
            out[key] = {
                "value": value,
                "source": "organization" if raw is not None else "default",
                "requires_restart": spec.requires_restart,
            }
        return out

    async def resolve_retrieval_top_k(
        self, db: AsyncSession, organization_id: int | None, fallback: int
    ) -> int:
        """检索 top_k 的真实消费入口。

        组织未设置（或行不存在 / 无组织上下文）时返回调用方既有默认值，
        绝不改变既有默认语义。防御性钳制在 [1, 50]（与请求 schema 同界）。
        """
        row = await self.get_row(db, organization_id)
        value = getattr(row, "retrieval_top_k", None) if row is not None else None
        if value is None:
            return int(fallback)
        return max(1, min(int(value), 50))

    async def allow_privacy_mode(self, db: AsyncSession, organization_id: int | None) -> bool:
        """组织是否允许成员开启隐私模式；未设置 = 允许（保持既有默认）。"""
        row = await self.get_row(db, organization_id)
        if row is None or row.allow_privacy_mode is None:
            return True
        return bool(row.allow_privacy_mode)

    async def skill_scripts_enabled(self, db: AsyncSession, organization_id: int | None) -> bool:
        """组织是否允许技能脚本；NULL/False 一律关闭（只有显式 True 生效）。"""
        row = await self.get_row(db, organization_id)
        return bool(row is not None and row.skill_scripts_enabled is True)

    async def get_effective_model(self, db: AsyncSession, organization_id: int | None) -> str:
        row = await self.get_row(db, organization_id)
        if row is not None and row.default_model:
            return row.default_model
        return _platform_model()

    async def get_runtime_policy(
        self, db: AsyncSession, organization_id: int | None
    ) -> RuntimePolicy:
        """一次查询解析聊天链路需要的全部设定。"""
        row = await self.get_row(db, organization_id)
        top_k = getattr(row, "retrieval_top_k", None) if row is not None else None
        privacy = (
            True if row is None or row.allow_privacy_mode is None else bool(row.allow_privacy_mode)
        )
        model = row.default_model if row is not None and row.default_model else _platform_model()
        return RuntimePolicy(
            retrieval_top_k=(max(1, min(int(top_k), 50)) if top_k is not None else None),
            allow_privacy_mode=privacy,
            default_model=model,
        )

    @staticmethod
    def _month_start_utc(now: datetime | None = None) -> datetime:
        """本月 1 日 00:00 UTC（月度聚合窗口起点）。"""
        current = now or datetime.now(UTC)
        return current.replace(day=1, hour=0, minute=0, second=0, microsecond=0)

    async def get_monthly_usage_summary(
        self, db: AsyncSession, organization_id: int | None
    ) -> MonthlyUsage:
        """本月已用 token（input+output）与成本（USD）——一次查询完成。

        配额判定与展示共用同一聚合口径：``token_usage_records`` 按 organizaion
        过滤、按 UTC 月初截断；成本事实来源是记录行上的 ``cost_usd``。
        值级闸门与 ``get_monthly_usage`` 同族：MySQL 返回 Decimal、SQLite 返回
        int/float；类型漂移按 0 处理并留 warning，绝不静默转换。
        """
        if organization_id is None:
            return MonthlyUsage(tokens=0, cost_usd=Decimal("0"))
        month_start = self._month_start_utc()
        stmt = select(
            func.coalesce(
                func.sum(TokenUsageRecord.input_tokens + TokenUsageRecord.output_tokens),
                0,
            ),
            func.coalesce(func.sum(TokenUsageRecord.cost_usd), 0),
        ).where(
            TokenUsageRecord.organization_id == int(organization_id),
            TokenUsageRecord.created_at >= month_start,
        )
        row = (await db.execute(stmt)).one()
        raw_tokens, raw_cost = row[0], row[1]
        tokens = _as_integer_scalar(raw_tokens)
        if tokens is None:
            # CodeQL：DB 标量类型（派生值）按敏感数据处理——完全固定文案、无参数。
            logger.warning("组织月度 token 用量读取值类型漂移，按 0 处理")
            tokens = 0
        cost = _as_decimal_scalar(raw_cost)
        if cost is None:
            # CodeQL：同上去参数化，固定文案。
            logger.warning("组织月度成本用量读取值类型漂移，按 0 处理")
            cost = Decimal("0")
        return MonthlyUsage(tokens=max(0, tokens), cost_usd=max(Decimal("0"), cost))

    async def get_monthly_usage(self, db: AsyncSession, organization_id: int | None) -> int:
        """本月已用 token（input + output）；管理端展示 + 配额判定共用。"""
        summary = await self.get_monthly_usage_summary(db, organization_id)
        return summary.tokens

    async def get_monthly_cost_usage(
        self, db: AsyncSession, organization_id: int | None
    ) -> Decimal:
        """本月已用成本（USD）；成本配额判定 + 管理端展示共用。"""
        summary = await self.get_monthly_usage_summary(db, organization_id)
        return summary.cost_usd

    async def get_tool_whitelist(
        self, db: AsyncSession, organization_id: int | None
    ) -> list[str] | None:
        """组织工具白名单（规范名，``None`` = 不限制）。

        解析失败按「未设置」处理并留 warning（与 ``parse_tool_whitelist`` 同一
        口径）；NULL / 空数组语义严格区分：``None`` 不限制，``[]`` = 无工具。
        """
        row = await self.get_row(db, organization_id)
        raw = getattr(row, "tool_whitelist", None) if row is not None else None
        return self.parse_tool_whitelist(raw)

    @staticmethod
    def merge_tool_whitelists(
        organization: list[str] | None, caller: list[str] | None
    ) -> list[str] | None:
        """合并组织白名单与调用方白名单：结果**永不比任一方更宽**。

        - 组织 None（未限制）→ 保留调用方现有名单（调用方更严格）；
        - 调用方 None（未限制）→ 采用组织名单（组织是唯一限制）；
        - 两者都非 None → 交集（按调用方顺序，规范名精确匹配）；
        - 任一方为 ``[]`` → 交集为空（显式「无工具」不得被另一方放宽）。
        """
        if organization is None:
            return caller
        if caller is None:
            return organization
        allowed = set(organization)
        return [name for name in caller if name in allowed]

    # ── 运行期策略强制执行 ──────────────────────────────────────────────

    @staticmethod
    def _next_month_start_utc(now: datetime | None = None) -> datetime:
        """下月 1 日 00:00 UTC（配额重置时点）。"""
        current = now or datetime.now(UTC)
        if current.month == 12:
            return datetime(current.year + 1, 1, 1, tzinfo=UTC)
        return datetime(current.year, current.month + 1, 1, tzinfo=UTC)

    async def ensure_monthly_quota(
        self,
        db: AsyncSession,
        organization_id: int | None,
        *,
        user: Any = None,
        request: Any = None,
    ) -> None:
        """入口级月度预算检查（token 配额 + 成本配额，批次十四 C4 / 六十一）。

        单一评估器：所有 LLM / RAG / Agent / 工作流 / 调度 / 公开 KB / MCP
        入口在调用前复用本方法，不在各入口重复实现阈值语义。

        语义（与计划书一致）：
        - 无组织上下文 / 两种配额都为 NULL → 放行（不限额）；
        - token 本月 ``used >= quota`` → ``QuotaExceededError``（429，
          ``ORG_TOKEN_QUOTA_EXCEEDED``）；
        - 成本本月 ``used >= quota`` → ``OrgCostQuotaExceededError``（429，
          ``ORG_COST_QUOTA_EXCEEDED``）；两者 detail 均带 used/quota/reset_at；
        - 显式 ``user.is_superuser`` → 放行，并按命中口径写审计
          ``org_token_quota_bypass`` / ``org_cost_quota_bypass``（审计失败只
          warning，不反噬请求）；
        - 达到告警阈值时尽力派发去重通知；**告警失败绝不阻断业务**；
        - **读取失败 fail-open**：管理面策略库抖动不得把正常聊天打死；按
          不限额处理并留 warning + metric 供观测。

        v1 **不预扣**：并发请求只在进入时各读一次聚合，允许短暂超限（计划书
        明确接受）。本方法必须在任何 LLM 调用 / SSE 首帧之前调用。
        """
        if organization_id is None:
            # 显式策略：无组织上下文的内部任务（reconcile/内部维护）不归属任何
            # 租户预算，按不限额放行；用独立计数留痕，绝不静默。
            BUDGET_NO_ORG_CONTEXT_TOTAL.inc()
            return
        try:
            snapshot = await self._get_quota_snapshot(db, organization_id)
        except Exception:  # noqa: BLE001 — fail-open 是显式策略
            # CodeQL：异常消息可能含查询值/凭据——完全固定文案、无参数。
            BUDGET_POLICY_READ_FAILURES.inc()
            logger.warning("组织月度预算读取失败（fail-open，按不限额处理）")
            return

        if snapshot.token_quota is None and snapshot.cost_quota is None:
            return

        # 阈值告警是旁路观测：先尽力派发，再执行硬停；任何失败只计数不抛出，
        # 保证告警系统故障绝不阻断业务请求。告警键查询有 60s 进程内缓存，
        # 超限稳态下每次调用零 DB 查询（批次六十七）。
        if snapshot.policy is not None:
            try:
                await self.dispatch_budget_alerts(
                    db,
                    organization_id,
                    row=snapshot.policy,
                    usage=snapshot.usage,
                    token_quota=snapshot.token_quota,
                    cost_quota=snapshot.cost_quota,
                )
            except Exception:  # noqa: BLE001 — 告警失败不得反噬业务
                BUDGET_ALERT_DISPATCH_FAILURES.inc()
                # CodeQL：固定文案、无参数。
                logger.warning("组织预算告警派发失败（不影响业务）")

        await self._evaluate_quota(
            snapshot,
            organization_id=organization_id,
            user=user,
            request=request,
        )

    async def _load_quota_snapshot(self, db: AsyncSession, organization_id: int) -> QuotaSnapshot:
        """读取一次 settings + 本月聚合，构造带 TTL 的快照。"""
        row = await self.get_row(db, organization_id)
        raw_token_quota = getattr(row, "monthly_token_quota", None) if row is not None else None
        raw_cost_quota = getattr(row, "monthly_cost_quota_usd", None) if row is not None else None
        # 值级闸门：接受真实 int 与整数值 Decimal（MySQL 驱动口径）；
        # bool / float / 非整数 Decimal 等一律按未设置 fail-open，绝不
        # int() 静默转换成 1 而误判「已超限」。
        token_quota = _as_integer_scalar(raw_token_quota)
        if raw_token_quota is not None and token_quota is None:
            # CodeQL：固定文案、无参数。
            logger.warning("组织月度配额值类型漂移，按未设置处理")
        cost_quota = _as_decimal_scalar(raw_cost_quota)
        if raw_cost_quota is not None and cost_quota is None:
            # CodeQL：固定文案、无参数。
            logger.warning("组织成本配额值类型漂移，按未设置处理")
        expires_at = time.monotonic() + QUOTA_SNAPSHOT_TTL_SECONDS
        if token_quota is None and cost_quota is None:
            # 不限额：不查用量、不派发告警（与旧行为一致）。
            return QuotaSnapshot(
                expires_at=expires_at,
                token_quota=None,
                cost_quota=None,
                usage=MonthlyUsage(tokens=0, cost_usd=Decimal("0")),
                policy=None,
            )
        usage = await self.get_monthly_usage_summary(db, organization_id)
        policy = (
            BudgetAlertPolicy(
                budget_alert_enabled=getattr(row, "budget_alert_enabled", None),
                budget_warning_thresholds=getattr(row, "budget_warning_thresholds", None),
                budget_alert_recipients=getattr(row, "budget_alert_recipients", None),
            )
            if row is not None
            else None
        )
        return QuotaSnapshot(
            expires_at=expires_at,
            token_quota=token_quota,
            cost_quota=cost_quota,
            usage=usage,
            policy=policy,
        )

    async def _get_quota_snapshot(self, db: AsyncSession, organization_id: int) -> QuotaSnapshot:
        """命中缓存直接返回；未命中时按组织加锁，避免并发刷新风暴。

        刷新在途期间若发生失效（settings/用量写入），代次会变化；此时本次
        刷新读到的可能是旧数据，绝不能写回缓存。重试到代次稳定为止；持续
        竞争则返回但不缓存（下一次检查重新读库）。
        """
        org_id = int(organization_id)
        snapshot = _QUOTA_SNAPSHOTS.get(org_id)
        if snapshot is not None and snapshot.expires_at > time.monotonic():
            return snapshot
        lock = _QUOTA_LOCKS.setdefault(org_id, asyncio.Lock())
        async with lock:
            snapshot = _QUOTA_SNAPSHOTS.get(org_id)
            if snapshot is not None and snapshot.expires_at > time.monotonic():
                return snapshot
            for _attempt in range(_QUOTA_REFRESH_ATTEMPTS):
                generation = _QUOTA_GENERATIONS.get(org_id, 0)
                snapshot = await self._load_quota_snapshot(db, org_id)
                if _QUOTA_GENERATIONS.get(org_id, 0) == generation:
                    _QUOTA_SNAPSHOTS[org_id] = snapshot
                    return snapshot
            # 持续被并发写入打断：不写回旧快照，交给下一次检查重读。
            return snapshot

    def cached_quota_snapshot(self, organization_id: int | None) -> QuotaSnapshot | None:
        """只读缓存快照（playground 每调用闸门的零 DB 快路径）。"""
        if organization_id is None:
            return None
        snapshot = _QUOTA_SNAPSHOTS.get(int(organization_id))
        if snapshot is not None and snapshot.expires_at > time.monotonic():
            return snapshot
        return None

    async def ensure_monthly_quota_cached(
        self,
        session_factory: Callable[[], Any],
        organization_id: int | None,
        *,
        user: Any = None,
        request: Any = None,
    ) -> None:
        """短会话版本：缓存命中时零 DB 查询，未命中才开会话刷新快照。

        供 Prompt Playground 等「每次 LLM 调用前都检查」的热路径使用；语义与
        ``ensure_monthly_quota`` 完全一致（硬停 / 429 / fail-open）。
        """
        if organization_id is None:
            BUDGET_NO_ORG_CONTEXT_TOTAL.inc()
            return
        snapshot = self.cached_quota_snapshot(organization_id)
        if snapshot is not None:
            await self._evaluate_quota(
                snapshot,
                organization_id=int(organization_id),
                user=user,
                request=request,
            )
            return
        async with session_factory() as db:
            await self.ensure_monthly_quota(db, organization_id, user=user, request=request)
            await db.commit()

    async def _evaluate_quota(
        self,
        snapshot: QuotaSnapshot,
        *,
        organization_id: int,
        user: Any = None,
        request: Any = None,
    ) -> None:
        """对快照执行硬停判定（超管旁路 + 审计；否则 429）。"""
        usage = snapshot.usage
        token_quota = snapshot.token_quota
        cost_quota = snapshot.cost_quota
        if token_quota is not None and usage.tokens >= token_quota:
            if _quota_bypass_allowed(user, organization_id):
                await self._audit_quota_bypass(
                    organization_id=organization_id,
                    user=user,
                    used=usage.tokens,
                    quota=token_quota,
                    request=request,
                )
            else:
                raise QuotaExceededError(
                    detail={
                        "used": usage.tokens,
                        "quota": token_quota,
                        "reset_at": self._next_month_start_utc().isoformat(),
                    }
                )

        if cost_quota is not None and usage.cost_usd >= cost_quota:
            if _quota_bypass_allowed(user, organization_id):
                await self._audit_quota_bypass(
                    organization_id=organization_id,
                    user=user,
                    used=float(usage.cost_usd),
                    quota=float(cost_quota),
                    request=request,
                    action="org_cost_quota_bypass",
                    kind="cost",
                )
            else:
                raise OrgCostQuotaExceededError(
                    detail={
                        "used": float(usage.cost_usd),
                        "quota": float(cost_quota),
                        "reset_at": self._next_month_start_utc().isoformat(),
                    }
                )

    @staticmethod
    async def _audit_quota_bypass(
        *,
        organization_id: int,
        user: Any,
        used: int | float,
        quota: int | float,
        request: Any = None,
        action: str = "org_token_quota_bypass",
        kind: str = "token",
    ) -> None:
        """超管旁路审计（best-effort：审计失败只 warning）。"""
        try:
            await audit_service.log_activity(
                int(getattr(user, "id", 0) or 0),
                action,
                target_type="organization_settings",
                target_id=str(organization_id),
                detail=json.dumps(
                    {
                        "organization_id": int(organization_id),
                        "kind": kind,
                        "used": used,
                        "quota": quota,
                    },
                    ensure_ascii=False,
                ),
                request=request,
            )
        except Exception:  # noqa: BLE001 — 审计是旁路，不反噬请求
            # CodeQL：不记录异常消息/对象——完全固定文案、无参数。
            logger.warning("超管配额旁路审计写入失败")

    # ── 预算阈值告警（批次六十一）────────────────────────────────────────

    @staticmethod
    def _current_period_utc(now: datetime | None = None) -> str:
        """告警周期键：``YYYY-MM``（UTC，与月度聚合窗口同源）。"""
        return (now or datetime.now(UTC)).strftime("%Y-%m")

    @staticmethod
    def _threshold_percent(used: Decimal, quota: Decimal) -> Decimal:
        """用量 / 配额百分比；配额为 0 视为立即 100%（显式零预算）。"""
        if quota <= 0:
            return Decimal("100")
        return used * Decimal("100") / quota

    @classmethod
    def usage_percent(
        cls,
        used: int | float | Decimal,
        quota: int | float | Decimal | None,
    ) -> float | None:
        """管理端展示用百分比（配额 null / 值漂移返回 None，不臆造数字）。"""
        quota_d = _as_decimal_scalar(quota)
        used_d = _as_decimal_scalar(used)
        if quota_d is None or used_d is None:
            return None
        return float(cls._threshold_percent(used_d, quota_d))

    async def dispatch_budget_alerts(
        self,
        db: AsyncSession,
        organization_id: int,
        *,
        row: Any,
        usage: MonthlyUsage,
        token_quota: int | None,
        cost_quota: Decimal | None,
    ) -> int:
        """按阈值派发去重预算告警；返回新建告警数。

        ``row`` 可以是 OrganizationSettings，也可以是快照里的
        ``BudgetAlertPolicy``（属性名一致）。去重真源仍是 ``budget_alerts``
        唯一约束 ``(org, period, threshold, kind)``；批次六十七起已存在告警键
        额外缓存 ``QUOTA_ALERT_KEYS_TTL_SECONDS``，超限稳态下不再每次调用都
        查询告警表。通知复用站内 ``notification_service``，接收人默认组织
        管理员；告警失败由调用方兜底（不阻断业务）。
        """
        if getattr(row, "budget_alert_enabled", None) is False:
            return 0
        thresholds = self.parse_budget_warning_thresholds(
            getattr(row, "budget_warning_thresholds", None)
        )
        if not thresholds:
            return 0
        recipients_config = self.parse_budget_alert_recipients(
            getattr(row, "budget_alert_recipients", None)
        )
        period = self._current_period_utc()
        checks: list[tuple[str, Decimal | None, Decimal]] = [
            (
                "token",
                (Decimal(token_quota) if token_quota is not None else None),
                Decimal(usage.tokens),
            ),
            ("cost", cost_quota, usage.cost_usd),
        ]

        created_count = 0
        # 只对已跨过阈值的 (kind, threshold) 做「先读后写」：未跨阈值时零查询，
        # 已存在时零写尝试；唯一约束仍是并发下的最终去重真源。
        pending: list[tuple[str, Decimal, Decimal, int]] = []
        for kind, quota, used in checks:
            if quota is None:
                continue
            percent = self._threshold_percent(used, quota)
            for threshold in thresholds:
                if percent >= Decimal(threshold):
                    pending.append((kind, used, quota, threshold))
        if not pending:
            return 0

        existing = await self._existing_budget_alert_keys(db, organization_id, period)
        for kind, used, quota, threshold in pending:
            if (kind, threshold) in existing:
                continue
            created = await self._create_budget_alert(
                db,
                organization_id=organization_id,
                period=period,
                threshold=threshold,
                kind=kind,
                used=used,
                quota=quota,
            )
            if not created:
                # 并发下另一个请求先落库：按已告警处理，不重复通知。
                existing.add((kind, threshold))
                _remember_budget_alert_key(organization_id, period, kind, threshold)
                continue
            existing.add((kind, threshold))
            _remember_budget_alert_key(organization_id, period, kind, threshold)
            created_count += 1
            await self._notify_budget_alert(
                db,
                organization_id=organization_id,
                period=period,
                threshold=threshold,
                kind=kind,
                used=used,
                quota=quota,
                percent=self._threshold_percent(used, quota),
                recipients_config=recipients_config,
            )

        if created_count:
            # 告警行必须跨请求持久化（去重键下一次才能生效）。提交失败只
            # warning + metric：告警是旁路，不影响业务响应。
            try:
                await db.commit()
            except Exception:  # noqa: BLE001 — 告警旁路不得反噬业务
                BUDGET_ALERT_COMMIT_FAILURES.inc()
                # 回滚后的告警键不能留在缓存里，否则 TTL 内无法重试。
                _ALERT_KEYS_CACHE.pop((int(organization_id), period), None)
                # CodeQL：固定文案、无参数。
                logger.warning("组织预算告警持久化失败（不影响业务）")
        return created_count

    async def _existing_budget_alert_keys(
        self,
        db: AsyncSession,
        organization_id: int,
        period: str,
    ) -> set[tuple[str, int]]:
        """本组织本周期已存在的告警键（kind, threshold）——带 TTL 的只读查询。"""
        cache_key = (int(organization_id), str(period))
        cached = _ALERT_KEYS_CACHE.get(cache_key)
        if cached is not None and cached[0] > time.monotonic():
            return set(cached[1])
        stmt = select(BudgetAlert.kind, BudgetAlert.threshold).where(
            BudgetAlert.organization_id == int(organization_id),
            BudgetAlert.period == period,
        )
        keys = frozenset(
            (str(kind), int(threshold)) for kind, threshold in (await db.execute(stmt)).all()
        )
        _ALERT_KEYS_CACHE[cache_key] = (
            time.monotonic() + QUOTA_ALERT_KEYS_TTL_SECONDS,
            keys,
        )
        return set(keys)

    async def _create_budget_alert(
        self,
        db: AsyncSession,
        *,
        organization_id: int,
        period: str,
        threshold: int,
        kind: str,
        used: Decimal,
        quota: Decimal,
    ) -> bool:
        """插入一条告警；唯一约束冲突 = 已告警过，返回 False（去重）。"""
        try:
            # savepoint 保证唯一冲突只回滚本行，不破坏调用方事务。
            async with db.begin_nested():
                db.add(
                    BudgetAlert(
                        organization_id=organization_id,
                        period=period,
                        threshold=threshold,
                        kind=kind,
                        status="created",
                        used_value=used,
                        quota_value=quota,
                    )
                )
                await db.flush()
            return True
        except IntegrityError:
            return False

    async def _notify_budget_alert(
        self,
        db: AsyncSession,
        *,
        organization_id: int,
        period: str,
        threshold: int,
        kind: str,
        used: Decimal,
        quota: Decimal,
        percent: Decimal,
        recipients_config: list[int] | None,
    ) -> None:
        """给接收人发站内通知；单收件人失败不影响其它收件人/业务。"""
        recipients = await self.resolve_budget_alert_recipients(
            db, organization_id, recipients_config
        )
        if not recipients:
            return
        kind_label = "token" if kind == "token" else "成本（USD）"
        used_text = str(int(used)) if kind == "token" else f"${used:.4f}"
        quota_text = str(int(quota)) if kind == "token" else f"${quota:.4f}"
        title = f"组织 {organization_id} 预算告警：{period} {kind_label} 用量达到 {threshold}%"
        content = (
            f"组织 {organization_id} 在 {period} 的{kind_label}用量为 {used_text}，"
            f"配额 {quota_text}，已用 {percent:.1f}%，达到告警阈值 {threshold}%。"
            "请前往组织设置的成本控制台查看。"
        )
        for user_id in recipients:
            try:
                await notification_service.create_notification(
                    db,
                    user_id,
                    title=title,
                    content=content,
                    type="system",
                    target_route="OrganizationSettings",
                    target_id=str(organization_id),
                )
            except Exception:  # noqa: BLE001 — 单收件人失败不阻断其余
                BUDGET_ALERT_NOTIFY_FAILURES.inc()
                # CodeQL：固定文案、无参数。
                logger.warning("组织预算告警通知写入失败（不影响业务）")

        # 批次六十八：同时投递邮件（outbox；失败不阻断业务/站内通知）。
        # 只发送到仍在组织内的有效成员邮箱；语言按个人设置回退 zh。
        try:
            org_name = (
                await db.execute(
                    select(Organization.name).where(Organization.id == int(organization_id))
                )
            ).scalar_one_or_none() or str(organization_id)
            user_rows = (
                await db.execute(
                    select(User.id, User.email).where(
                        User.id.in_(recipients),
                        User.is_active.is_(True),
                        User.email.is_not(None),
                    )
                )
            ).all()
            for recipient_id, recipient_email in user_rows:
                if not recipient_email:
                    continue
                # 批次七十八：组织/用户预算邮件偏好（站内通知已在上方创建）。
                if not await email_service.email_notifications_allowed(
                    db, int(recipient_id), "budget", int(organization_id)
                ):
                    continue
                locale = await email_service.user_locale(db, int(recipient_id))
                await email_service.send_email(
                    db,
                    organization_id=int(organization_id),
                    recipient=recipient_email,
                    template="budget_alert",
                    locale=locale,
                    context={
                        "org_name": org_name,
                        "period": period,
                        "kind_label": kind_label,
                        "used": used_text,
                        "quota": quota_text,
                        "percent": f"{percent:.1f}",
                        "threshold": threshold,
                    },
                )
        except Exception:  # noqa: BLE001 — 邮件是旁路
            BUDGET_ALERT_NOTIFY_FAILURES.inc()
            logger.warning("组织预算告警邮件投递失败（不影响业务）")

    async def resolve_budget_alert_recipients(
        self,
        db: AsyncSession,
        organization_id: int,
        configured: list[int] | None,
    ) -> list[int]:
        """解析告警接收人：配置的非空列表优先（且必须仍是本组织有效成员），
        否则回退到本组织管理员（权威来源：user_organization_role_association）。
        """
        if configured:
            stmt = select(User.id).where(
                User.id.in_(configured),
                User.is_active.is_(True),
                or_(
                    User.organization_id == int(organization_id),
                    User.id.in_(
                        select(user_organization.c.user_id).where(
                            user_organization.c.organization_id == int(organization_id)
                        )
                    ),
                ),
            )
            ids = [int(row[0]) for row in (await db.execute(stmt)).all()]
            if ids:
                return ids
        stmt = (
            select(distinct(user_organization_role_association.c.user_id))
            .join(Role, Role.id == user_organization_role_association.c.role_id)
            .join(User, User.id == user_organization_role_association.c.user_id)
            .where(
                user_organization_role_association.c.organization_id == int(organization_id),
                Role.name == ORG_ADMIN_ROLE_NAME,
                User.is_active.is_(True),
            )
        )
        return [int(row[0]) for row in (await db.execute(stmt)).all()]

    # ── 序列化 / 解析 ─────────────────────────────────────────────────

    @staticmethod
    def parse_tool_whitelist(raw: str | None) -> list[str] | None:
        if raw is None:
            return None
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            logger.warning("organization_settings.tool_whitelist 不是合法 JSON，按未设置处理")
            return None
        if not isinstance(data, list):
            return None
        return [item for item in data if isinstance(item, str)]

    @staticmethod
    def serialize_tool_whitelist(values: list[str] | None) -> str | None:
        if values is None:
            return None
        return json.dumps(values, ensure_ascii=False)

    @staticmethod
    def parse_budget_warning_thresholds(raw: Any) -> list[int]:
        """阈值 JSON → 合法百分比列表（1-100，去重升序）。

        ``None`` = 未设置 → 默认 [80, 100]；显式 ``[]`` = 不产生阈值告警；
        非法 JSON/非数组/非 int/越界项被忽略（数据漂移不得把告警打成 500）。
        """
        if raw is None:
            return list(DEFAULT_BUDGET_WARNING_THRESHOLDS)
        data = raw
        if isinstance(raw, str):
            try:
                data = json.loads(raw)
            except (TypeError, ValueError):
                logger.warning(
                    "organization_settings.budget_warning_thresholds 不是合法 JSON，按默认处理"
                )
                return list(DEFAULT_BUDGET_WARNING_THRESHOLDS)
        if not isinstance(data, list):
            logger.warning("organization_settings.budget_warning_thresholds 不是数组，按默认处理")
            return list(DEFAULT_BUDGET_WARNING_THRESHOLDS)
        values: list[int] = []
        for item in data:
            if isinstance(item, bool) or not isinstance(item, int):
                continue
            if 1 <= item <= 100 and item not in values:
                values.append(item)
        return sorted(values)

    @staticmethod
    def parse_budget_alert_recipients(raw: Any) -> list[int] | None:
        """接收人 JSON → 正整数 user id 列表；``None``/空 = 回退组织管理员。"""
        if raw is None:
            return None
        data = raw
        if isinstance(raw, str):
            try:
                data = json.loads(raw)
            except (TypeError, ValueError):
                logger.warning(
                    "organization_settings.budget_alert_recipients 不是合法 JSON，按管理员回退"
                )
                return None
        if not isinstance(data, list):
            logger.warning("organization_settings.budget_alert_recipients 不是数组，按管理员回退")
            return None
        ids: list[int] = []
        for item in data:
            if isinstance(item, bool) or not isinstance(item, int) or item <= 0:
                continue
            if item not in ids:
                ids.append(item)
        return ids or None

    # ── 写入 ──────────────────────────────────────────────────────────

    async def update_settings(
        self,
        db: AsyncSession,
        organization_id: int,
        updates: dict[str, Any],
    ) -> tuple[OrganizationSettings | None, dict[str, dict[str, Any]]]:
        """应用部分更新（键必须属于 SETTING_SPECS）。

        返回 (行, 变更集)。变更集只包含真正变化的键，供审计使用；
        值语义：``None`` = 清除覆盖（回退平台默认），``[]`` = 显式「无工具」
        （区别于未设置）。空更新不会创建空行。
        """
        known_updates = {key: value for key, value in updates.items() if key in SETTING_SPECS}
        if not known_updates:
            return await self.get_row(db, organization_id), {}

        row = await self.get_row(db, organization_id)
        if row is None:
            # 显式 null = 清除覆盖；行本就不存在时是无操作，不凭空建一行。
            if all(value is None for value in known_updates.values()):
                return None, {}
            row = OrganizationSettings(organization_id=organization_id)
            try:
                # 并发首次写入：唯一约束冲突时回滚到 savepoint 后重读对手行，
                # 不把正常竞态打成 500，也不丢外层事务里的其它写入。
                async with db.begin_nested():
                    db.add(row)
                    await db.flush()
            except IntegrityError:
                row = await self.get_row(db, organization_id)
                if row is None:
                    raise

        changes: dict[str, dict[str, Any]] = {}
        for key, value in known_updates.items():
            if key == "tool_whitelist":
                new_value = self.serialize_tool_whitelist(value)
            else:
                new_value = value
            old_value = getattr(row, key)
            if old_value == new_value:
                continue
            changes[key] = {"old": old_value, "new": new_value}
            setattr(row, key, new_value)

        await db.commit()
        await db.refresh(row)
        # 批次六十七：配额/告警策略变更必须立刻让预算快照失效，下一次 LLM
        # 入口检查看到新值（而不是等 TTL）。用量写入走 invalidate_quota_snapshot。
        invalidate_quota_cache(organization_id)
        return row, changes


organization_settings_service = OrganizationSettingsService()


async def enforce_organization_quota(
    session_factory: Callable[[], Any],
    organization_id: int | None,
    *,
    user_id: int | None = None,
) -> None:
    """入口级预算检查的短会话封装（RPC / ACP / worker / headless / IM 复用）。

    行为契约：
    - 有组织上下文：打开短会话（读用户 → 单一评估器）；**只有**
      ``QuotaExceededError`` 会向上抛出，其余异常按 fail-open 计数后放行；
    - 无组织上下文：平台内部任务不归属租户预算，按不限额放行并计数
      （``org_budget_no_org_context_total``），绝不静默打开无主会话。
    """
    if organization_id is None:
        BUDGET_NO_ORG_CONTEXT_TOTAL.inc()
        return

    async def _check() -> None:
        async with session_factory() as db:
            user = await db.get(User, int(user_id)) if user_id is not None else None
            await organization_settings_service.ensure_monthly_quota(db, organization_id, user=user)

    try:
        # 有界等待：慢 DB/连接池不得阻塞入口；超时按 fail-open 计数放行。
        await asyncio.wait_for(_check(), timeout=QUOTA_CHECK_TIMEOUT_SECONDS)
    except QuotaExceededError:
        raise
    except TimeoutError:
        BUDGET_POLICY_READ_FAILURES.inc()
        # CodeQL：固定文案、无参数。
        logger.warning("组织预算检查超时（fail-open）")
    except Exception:  # noqa: BLE001 — 会话/策略不可用不得打死入口
        BUDGET_POLICY_READ_FAILURES.inc()
        # CodeQL：固定文案、无参数。
        logger.warning("组织预算检查会话不可用（fail-open）")

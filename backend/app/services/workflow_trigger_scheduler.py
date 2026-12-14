"""工作流触发器调度器（批次七十二）。

扫描 ``workflow_triggers`` 中到点的 schedule 触发器，**原子领取**后执行：

- 领取 = 同一事务内插入 ``workflow_trigger_runs(trigger_id, scheduled_for)``
  （唯一约束）+ 条件 UPDATE 推进 ``next_run_at``（WHERE enabled AND
  next_run_at = 读取值）。唯一约束冲突 → 另一个实例已领取，直接跳过：
  同一 scheduled_for 全集群只执行一次。
- 工作流停用/删除、固定版本丢失、触发器与工作流组织不一致 → 自动停用
  （reconcile，每个 tick 执行一次）。
- 单工作流并发上限：达到上限的到点运行记 ``skipped``（不排队，语义与
  scheduled_tasks 的重叠跳过一致），时刻表照常推进。
- 失败重试：同一运行记录内重试（``attempts`` 列），次数用尽后通知创建者；
  配额拒绝不重试（重试也不会通过）。

已知边界（明确记录，不静默）：单工作流并发上限是 **check-then-insert**
（先 COUNT running 再插入），不是数据库槽位锁。单进程内 tick 串行，因此
定时触发路径在本副本内不会越限；但同一瞬间的多个 Webhook 请求或**多副本**
部署的调度器可能同时越过上限。多副本生产部署应使用外部调度或后续引入
``(workflow_id, slot)`` 唯一键；同一 ``scheduled_for`` 的原子去重不受此影响。

可测性：``clock`` / ``session_factory`` / ``executor`` / ``notifier`` / ``sleep``
全部可注入；行为测试直接调 ``tick_once()``，不跑真实循环、不 sleep。
"""

from __future__ import annotations

import asyncio
import logging
import os
import secrets
import socket
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import func, or_, select, update
from sqlalchemy.exc import IntegrityError

from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.core.time_utils import utcnow
from app.exceptions import QuotaExceededError
from app.models.organization import user_organization
from app.models.user import User
from app.models.workflow import Workflow, WorkflowVersion
from app.models.workflow_trigger import (
    WorkflowSchedulerLease,
    WorkflowTrigger,
    WorkflowTriggerRun,
)
from app.services.scheduler.schedule import as_naive_utc
from app.services.workflow_trigger_service import (
    TriggerExecutionOutcome,
    execute_trigger,
    next_run_after,
)

logger = logging.getLogger(__name__)

__all__ = [
    "TriggerClaim",
    "WorkflowTriggerScheduler",
    "send_trigger_notification",
    "workflow_trigger_scheduler",
]


@dataclass(frozen=True)
class TriggerClaim:
    """一次成功领取的到点运行（脱离 ORM 会话后仍可用）。"""

    run_id: int
    trigger_id: int
    workflow_id: int
    trigger_name: str
    scheduled_for: datetime
    fired_at: datetime
    input_data: dict


async def send_trigger_notification(
    trigger_id: int, status: str, error: str | None, execution_id: int | None
) -> None:
    """向创建者发站内通知；不包含 secret 或 webhook 正文。"""
    from app.api.v1.endpoints.notifications import create_notification

    async with AsyncSessionLocal() as db:
        trigger = await db.get(WorkflowTrigger, trigger_id)
        if trigger is None:
            return
        failure = status in {"failed", "quota_exceeded"}
        title = f"工作流触发器运行{'失败' if failure else status}"
        parts = [f"触发器 #{trigger.id}（工作流 #{trigger.workflow_id}）状态：{status}。"]
        if error:
            parts.append(f"原因：{error[:300]}")
        if execution_id is not None:
            parts.append(f"执行记录：{execution_id}")
        await create_notification(
            db,
            user_id=trigger.created_by,
            title=title,
            content=" ".join(parts),
            type="workflow_trigger",
            target_route="Workflow",
            target_id=str(execution_id or trigger.id),
        )


class WorkflowTriggerScheduler:
    """调度引擎；生产用模块级单例 ``workflow_trigger_scheduler``。"""

    def __init__(
        self,
        *,
        clock=None,
        poll_seconds: int | None = None,
        executor=None,
        notifier=None,
        session_factory=None,
        sleep=None,
    ) -> None:
        self._clock = clock or utcnow
        self._poll_seconds = poll_seconds
        self._execute = executor or execute_trigger
        self._notify = notifier or send_trigger_notification
        self._session_factory = session_factory
        self._sleep = sleep or asyncio.sleep
        self._lock = asyncio.Lock()
        self._in_flight: dict[int, asyncio.Task] = {}
        # 批次七十七：组织级扇出计数（跟随 _in_flight 生命周期增减）。
        self._in_flight_by_org: dict[int, int] = {}
        # leader 租约的持有者 id：进程 + 随机后缀，重启后视为新实例。
        self._leader_id = (f"{socket.gethostname()}:{os.getpid()}:{secrets.token_hex(8)}")[:128]
        # 对账轮转游标：LIMIT 不能总是从 id 最小的一批开始，否则有效触发器
        # 长期占满窗口、后面失效的触发器永远得不到停用（批次七十五复审）。
        self._reconcile_cursor: int = 0

    def now(self) -> datetime:
        return as_naive_utc(self._clock())

    def _session(self):
        factory = self._session_factory or AsyncSessionLocal
        return factory()

    @property
    def poll_seconds(self) -> int:
        if self._poll_seconds is not None:
            return max(1, int(self._poll_seconds))
        return max(5, int(settings.WORKFLOW_TRIGGER_POLL_SECONDS))

    @property
    def in_flight_count(self) -> int:
        return sum(1 for task in self._in_flight.values() if not task.done())

    # ── 循环 ────────────────────────────────────────────────────────

    async def run_loop(self) -> None:
        while True:
            try:
                await self.tick_once()
            except asyncio.CancelledError:
                break
            except Exception as exc:  # noqa: BLE001 — 单次 tick 失败不终止循环
                logger.error("工作流触发器调度 tick 异常: %s", exc)
            try:
                await self._sleep(self.poll_seconds)
            except asyncio.CancelledError:
                break

    async def wait_for_idle(self) -> None:
        tasks = list(self._in_flight.values())
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def tick_once(self, now: datetime | None = None) -> list[int]:
        """扫描并领取到点触发器；返回本次发起执行的触发器 id 列表。

        批次七十七 P1：同一时刻只有 leader 副本扫描/领取（DB 租约）；领取
        数量同时受全局与组织级并发上限约束——达到上限时保留 ``next_run_at``
        不领取，由后续 tick 消化，避免积压时一次性创建成千上万个任务。
        """
        now = as_naive_utc(now) if now is not None else self.now()
        async with self._lock:
            if not await self._acquire_leader(now):
                logger.debug("工作流触发器调度：本副本不是 leader，跳过本 tick")
                return []
            await self._reconcile(now)
            due = await self._load_due(now)
            fired: list[int] = []
            for row in due:
                if self._global_at_capacity():
                    logger.info(
                        "工作流触发器调度：全局并发上限已达（global=%s），"
                        "本 tick 剩余到点触发器留待后续",
                        self.in_flight_count,
                    )
                    break
                if self._org_at_capacity(row.organization_id):
                    # 批次七十七复审 F5：只跳过已达上限的组织，不能 break——
                    # 否则一个组织的积压会阻塞其它组织的到点运行（队头阻塞）。
                    logger.debug(
                        "工作流触发器调度：组织 %s 并发上限已达，跳过该行",
                        row.organization_id,
                    )
                    continue
                claim = await self._claim(row, now)
                if claim is None:
                    continue
                org_id = int(row.organization_id)
                task = asyncio.create_task(self._execute_and_finalize(claim))
                self._in_flight[claim.trigger_id] = task
                self._in_flight_by_org[org_id] = self._org_in_flight(org_id) + 1
                task.add_done_callback(
                    lambda t, tid=claim.trigger_id, oid=org_id: self._task_done(t, tid, oid)
                )
                fired.append(claim.trigger_id)
            return fired

    def _task_done(self, task: asyncio.Task, trigger_id: int, org_id: int) -> None:
        if self._in_flight.get(trigger_id) is task:
            self._in_flight.pop(trigger_id, None)
        remaining = self._org_in_flight(org_id) - 1
        if remaining > 0:
            self._in_flight_by_org[org_id] = remaining
        else:
            self._in_flight_by_org.pop(org_id, None)

    def _org_in_flight(self, org_id: int) -> int:
        return int(self._in_flight_by_org.get(int(org_id), 0))

    def _global_at_capacity(self) -> bool:
        global_limit = max(1, int(settings.WORKFLOW_TRIGGER_MAX_GLOBAL_CONCURRENCY))
        return self.in_flight_count >= global_limit

    def _org_at_capacity(self, org_id: int) -> bool:
        org_limit = max(1, int(settings.WORKFLOW_TRIGGER_MAX_CONCURRENT_PER_ORGANIZATION))
        return self._org_in_flight(org_id) >= org_limit

    def _at_capacity(self, org_id: int) -> bool:
        return self._global_at_capacity() or self._org_at_capacity(org_id)

    # ── leader 租约 ────────────────────────────────────────────────

    LEASE_NAME = "workflow_trigger_scheduler"

    async def _acquire_leader(self, now: datetime) -> bool:
        """条件 UPDATE 获取/续租 leader 租约；非 leader 返回 False。

        租约是尽力而为的扇出收敛（减少重复扫描/对账），不承担执行去重：
        即使两个副本同时认为自己是 leader，``(trigger_id, scheduled_for)``
        唯一约束仍保证同一调度时刻只执行一次。
        """
        lease_seconds = max(5, int(settings.WORKFLOW_TRIGGER_LEADER_LEASE_SECONDS))
        lease_until = now + timedelta(seconds=lease_seconds)
        async with self._session() as db:
            row = (
                await db.execute(
                    select(WorkflowSchedulerLease).where(
                        WorkflowSchedulerLease.name == self.LEASE_NAME
                    )
                )
            ).scalar_one_or_none()
            if row is None:
                db.add(
                    WorkflowSchedulerLease(
                        name=self.LEASE_NAME,
                        owner=self._leader_id,
                        expires_at=lease_until,
                        updated_at=now,
                    )
                )
                try:
                    await db.commit()
                    return True
                except IntegrityError:
                    # 另一副本先插入：回滚后按「已有行」路径条件接管。
                    await db.rollback()
                    return False
            if row.owner == self._leader_id or row.expires_at is None or row.expires_at < now:
                result = await db.execute(
                    update(WorkflowSchedulerLease)
                    .where(
                        WorkflowSchedulerLease.name == self.LEASE_NAME,
                        or_(
                            WorkflowSchedulerLease.owner == self._leader_id,
                            WorkflowSchedulerLease.expires_at.is_(None),
                            WorkflowSchedulerLease.expires_at < now,
                        ),
                    )
                    .values(owner=self._leader_id, expires_at=lease_until, updated_at=now)
                )
                if result.rowcount == 1:
                    await db.commit()
                    return True
                await db.rollback()
                return False
            await db.rollback()
            return False

    # ── 扫描 / 自动停用 ────────────────────────────────────────────

    async def _reconcile(self, now: datetime) -> list[int]:
        """自动停用失效触发器（工作流停用/删除、组织漂移、固定版本丢失）。

        同时清理「僵尸运行」：进程崩溃/重启后遗留的 running 运行记录超过
        时间预算（+60s 宽限）即收口为 failed——否则并发上限会被永久占满。
        """
        disabled: list[int] = []
        # 一次运行允许 (重试次数+1) 次尝试，每次最多运行预算；僵尸判定必须
        # 覆盖整条重试链，否则会把仍在进行的重试误杀并提前释放并发槽。
        attempts_budget = max(0, int(settings.WORKFLOW_TRIGGER_MAX_RETRIES)) + 1
        stale_cutoff = now - timedelta(
            seconds=max(1, int(settings.WORKFLOW_TRIGGER_MAX_RUNTIME_SECONDS)) * attempts_budget
            + 60
        )
        async with self._session() as db:
            stale_result = await db.execute(
                update(WorkflowTriggerRun)
                .where(
                    WorkflowTriggerRun.status == "running",
                    WorkflowTriggerRun.created_at < stale_cutoff,
                )
                .values(
                    status="failed",
                    error="执行中断（超过运行预算，进程可能重启）",
                    finished_at=now,
                )
            )
            batch = max(1, int(settings.WORKFLOW_TRIGGER_SCAN_BATCH))

            def _reconcile_stmt():
                return (
                    select(WorkflowTrigger, Workflow, User)
                    .outerjoin(Workflow, Workflow.id == WorkflowTrigger.workflow_id)
                    .outerjoin(User, User.id == WorkflowTrigger.created_by)
                    .where(WorkflowTrigger.enabled.is_(True))
                    .order_by(WorkflowTrigger.id)
                )

            stmt = _reconcile_stmt()
            if self._reconcile_cursor:
                stmt = stmt.where(WorkflowTrigger.id > self._reconcile_cursor)
            rows = list((await db.execute(stmt.limit(batch))).all())
            if len(rows) < batch and self._reconcile_cursor:
                # 环形扫描：越过末尾后从头补齐，保证每条启用触发器都会在
                # 有限个 tick 内被对账（失效项停用后自然退出集合）。
                wrapped = (
                    _reconcile_stmt()
                    .where(WorkflowTrigger.id <= self._reconcile_cursor)
                    .limit(batch - len(rows))
                )
                rows.extend((await db.execute(wrapped)).all())
            if rows:
                self._reconcile_cursor = int(rows[-1][0].id)
            else:
                self._reconcile_cursor = 0
            # 批次七十五 M-12：创建者离组后自动停用（不能以离组用户身份
            # 继续消费组织资源）。成员关系一次性批量查询，避免逐行 N+1。
            user_ids = {int(t.created_by) for t, _w, _u in rows if t.created_by is not None}
            memberships: set[tuple[int, int]] = set()
            if user_ids:
                membership_rows = await db.execute(
                    select(user_organization.c.user_id, user_organization.c.organization_id).where(
                        user_organization.c.user_id.in_(user_ids)
                    )
                )
                memberships = {(int(uid), int(oid)) for uid, oid in membership_rows.all()}
            version_cache: dict[int, set[int]] = {}
            for trigger, workflow, trigger_user in rows:
                reason: str | None = None
                if workflow is None or not workflow.is_active:
                    reason = "workflow_inactive"
                elif workflow.organization_id != trigger.organization_id:
                    reason = "organization_mismatch"
                elif trigger_user is None or not trigger_user.is_active:
                    reason = "creator_inactive"
                elif (
                    trigger_user.organization_id != trigger.organization_id
                    and (int(trigger.created_by), int(trigger.organization_id)) not in memberships
                ):
                    reason = "creator_left_organization"
                elif trigger.workflow_version_id is not None:
                    if trigger.workflow_id not in version_cache:
                        version_ids = (
                            await db.execute(
                                select(WorkflowVersion.id).where(
                                    WorkflowVersion.workflow_id == trigger.workflow_id
                                )
                            )
                        ).scalars()
                        version_cache[trigger.workflow_id] = set(version_ids)
                    if trigger.workflow_version_id not in version_cache[trigger.workflow_id]:
                        reason = "version_missing"
                if reason is None:
                    continue
                trigger.enabled = False
                trigger.next_run_at = None
                trigger.last_status = "auto_disabled"
                disabled.append(trigger.id)
            if disabled or (stale_result.rowcount or 0) > 0:
                await db.commit()
                if disabled:
                    logger.warning(
                        "工作流触发器自动停用 %s 个（工作流停用/版本丢失/组织漂移）",
                        len(disabled),
                    )
        for trigger_id in disabled:
            try:
                await self._notify(trigger_id, "auto_disabled", None, None)
            except Exception as exc:  # noqa: BLE001 — 通知失败不影响停用结果
                logger.warning("触发器 %s 自动停用通知失败: %s", trigger_id, exc)
        return disabled

    async def _load_due(self, now: datetime) -> list:
        """有界扫描到点触发器，按组织轮转（round-robin）返回。

        批次七十七复审 F5：若直接按 ``next_run_at`` 取前 N 行，一个组织的大量
        积压会占满扫描窗口，其它组织永远进不了本 tick（队头阻塞）。用窗口
        函数给每个组织内部按 (next_run_at, id) 编号，再按 (org_rank, time)
        取前 N：每个组织先出第一条，再出第二条……，扫描有界且跨组织公平。

        批次八十：窗口函数此前覆盖**全部**到点行（``WHERE next_run_at <= now``
        再全量排序）。积压上千行时每个 tick 都要物化/排序所有到点行。现在
        先用 ``(enabled, next_run_at)`` 索引做**有界候选扫描**（LIMIT
        ``batch * 4``），再只在候选窗口内做组织轮转。窗口外的组织最多被
        积压组织延迟几个 tick；每次领取都会把 ``next_run_at`` 推进到未来，
        队列会持续收敛，且单次 DB 工作量恒有上界。
        """
        batch = max(1, int(settings.WORKFLOW_TRIGGER_SCAN_BATCH))
        # 候选窗口至少覆盖 batch 行，再乘 4 留出跨组织轮转空间；上限防止
        # 配置异常把内存/排序放大到无界。刻意不在 SQL 里用 row_number()：
        # 窗口函数会在 LIMIT 之前对**全部**到点行计算，仍是无界排序；候选
        # 扫描只按索引序取有界行，轮转在 Python 内完成。
        candidate_limit = max(batch, min(batch * 4, 10_000))
        candidates = (
            select(
                WorkflowTrigger.id.label("id"),
                WorkflowTrigger.organization_id.label("organization_id"),
                WorkflowTrigger.workflow_id.label("workflow_id"),
                WorkflowTrigger.cron.label("cron"),
                WorkflowTrigger.timezone.label("timezone"),
                WorkflowTrigger.next_run_at.label("next_run_at"),
                WorkflowTrigger.input_mapping_json.label("input_mapping_json"),
            )
            .join(Workflow, Workflow.id == WorkflowTrigger.workflow_id)
            .join(User, User.id == WorkflowTrigger.created_by)
            .where(
                WorkflowTrigger.enabled.is_(True),
                WorkflowTrigger.trigger_type == "schedule",
                WorkflowTrigger.next_run_at.isnot(None),
                WorkflowTrigger.next_run_at <= now,
                Workflow.is_active.is_(True),
                User.is_active.is_(True),
            )
            .order_by(WorkflowTrigger.next_run_at, WorkflowTrigger.id)
            .limit(candidate_limit)
        )
        async with self._session() as db:
            result = await db.execute(candidates)
            rows = list(result.all())
        # 组织轮转：每个组织先出最早一条，再出第二条……。候选已按
        # (next_run_at, id) 有界截断，因此本次排序/内存上界 = candidate_limit。
        buckets: dict[int, list] = {}
        org_order: list[int] = []
        for row in rows:
            org_key = int(row.organization_id)
            if org_key not in buckets:
                buckets[org_key] = []
                org_order.append(org_key)
            buckets[org_key].append(row)
        selected: list = []
        while len(selected) < batch:
            progressed = False
            for org_key in org_order:
                bucket = buckets.get(org_key)
                if not bucket:
                    continue
                selected.append(bucket.pop(0))
                progressed = True
                if len(selected) >= batch:
                    break
            if not progressed:
                break
        return selected

    # ── 原子领取 ────────────────────────────────────────────────────

    async def _claim(self, row, now: datetime) -> TriggerClaim | None:
        cron = row.cron or ""
        next_run = next_run_after(cron, row.timezone or "UTC", now)
        if next_run is None:
            # cron 存量数据损坏：停用而不是每个 tick 空转。
            async with self._session() as db:
                trigger = await db.get(WorkflowTrigger, row.id)
                if trigger is not None:
                    trigger.enabled = False
                    trigger.next_run_at = None
                    trigger.last_status = "auto_disabled"
                    await db.commit()
            return None

        scheduled_for = as_naive_utc(row.next_run_at)
        limit = max(1, int(settings.WORKFLOW_TRIGGER_MAX_CONCURRENT_PER_WORKFLOW))
        async with self._session() as db:
            running = (
                await db.execute(
                    select(func.count())
                    .select_from(WorkflowTriggerRun)
                    .join(WorkflowTrigger, WorkflowTrigger.id == WorkflowTriggerRun.trigger_id)
                    .where(
                        WorkflowTrigger.workflow_id == row.workflow_id,
                        WorkflowTriggerRun.status == "running",
                    )
                )
            ).scalar_one()
            skipped = running >= limit
            run = WorkflowTriggerRun(
                trigger_id=row.id,
                status="skipped" if skipped else "running",
                scheduled_for=scheduled_for,
                started_at=None if skipped else now,
                finished_at=now if skipped else None,
                error=(f"工作流并发上限 {limit} 已达，本次跳过" if skipped else None),
            )
            db.add(run)
            try:
                await db.flush()
            except IntegrityError:
                # 另一实例已为同一 scheduled_for 建立运行记录：去重生效。
                await db.rollback()
                return None
            run_id = run.id

            values = {
                "next_run_at": next_run,
                "last_status": "skipped" if skipped else "running",
            }
            if not skipped:
                values["last_run_at"] = now
            result = await db.execute(
                update(WorkflowTrigger)
                .where(
                    WorkflowTrigger.id == row.id,
                    WorkflowTrigger.enabled.is_(True),
                    WorkflowTrigger.next_run_at == scheduled_for,
                )
                .values(**values)
            )
            if result.rowcount is None or result.rowcount <= 0:
                await db.rollback()
                return None
            await db.commit()
            if skipped:
                logger.warning("工作流触发器 %s 到点但工作流并发上限已达，本次跳过", row.id)
                return None
            return TriggerClaim(
                run_id=run_id,
                trigger_id=row.id,
                workflow_id=row.workflow_id,
                trigger_name=f"#{row.id}",
                scheduled_for=scheduled_for,
                fired_at=now,
                input_data=dict(row.input_mapping_json or {}),
            )

    # ── 执行 + 重试 + 收尾 ─────────────────────────────────────────

    async def _execute_and_finalize(self, claim: TriggerClaim) -> None:
        retries = max(0, int(settings.WORKFLOW_TRIGGER_MAX_RETRIES))
        attempts = 0
        outcome: TriggerExecutionOutcome | None = None
        while attempts <= retries:
            attempts += 1
            try:
                outcome = await self._execute(
                    claim.trigger_id,
                    input_data=claim.input_data,
                    is_test=False,
                    session_factory=self._session_factory,
                    trigger_run_id=claim.run_id,
                )
            except QuotaExceededError as exc:
                # 配额拒绝不重试：重试不会改变配额。不记录异常 detail 里的用量数据。
                outcome = TriggerExecutionOutcome("quota_exceeded", None, error=exc.message)
                break
            except asyncio.CancelledError:
                outcome = TriggerExecutionOutcome("failed", None, error="执行被取消")
                break
            except Exception as exc:  # noqa: BLE001 — 执行器异常按失败收口
                outcome = TriggerExecutionOutcome(
                    "failed", None, error=f"{type(exc).__name__}: {exc}"
                )
            if outcome.status in {"success", "paused", "cancelled"}:
                # 取消是终态（与引擎语义一致），绝不重试。
                break
            if attempts > retries:
                break
            logger.warning(
                "工作流触发器 %s 第 %s 次尝试失败，准备重试: %s",
                claim.trigger_id,
                attempts,
                outcome.error,
            )

        assert outcome is not None
        error_text = outcome.error[:2000] if outcome.error else None
        finished_at = None if outcome.status == "paused" else self.now()
        try:
            async with self._session() as db:
                # 批次八十 P1：终态 CAS。人工取消/拒绝经
                # ``sync_trigger_run_status`` 可能已把运行记录置为 cancelled/
                # failed；调度器不得用迟到的成功结果覆盖，也不得改写
                # trigger.last_status。只有仍处于 running 的运行记录才能被本次
                # 执行收口。
                run_updated = await db.execute(
                    update(WorkflowTriggerRun)
                    .where(
                        WorkflowTriggerRun.id == claim.run_id,
                        WorkflowTriggerRun.status == "running",
                    )
                    .values(
                        status=outcome.status,
                        execution_id=outcome.execution_id,
                        attempts=attempts,
                        error=error_text,
                        finished_at=finished_at,
                    )
                )
                if run_updated.rowcount:
                    trigger = await db.get(WorkflowTrigger, claim.trigger_id)
                    if trigger is not None:
                        trigger.last_run_at = claim.fired_at
                        trigger.last_status = outcome.status
                else:
                    logger.info(
                        "工作流触发器 %s 运行记录已终态（非 running），保留既有状态，"
                        "丢弃本次 outcome=%s",
                        claim.trigger_id,
                        outcome.status,
                    )
                await db.commit()
        except Exception:  # noqa: BLE001 — 结果落库失败不能吞掉日志
            logger.exception("工作流触发器 %s 运行结果落库失败", claim.trigger_id)

        if outcome.status in {"failed", "quota_exceeded"}:
            try:
                await self._notify(
                    claim.trigger_id, outcome.status, outcome.error, outcome.execution_id
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("触发器 %s 失败通知发送失败: %s", claim.trigger_id, exc)

        logger.info(
            "工作流触发器 %s 运行结束: status=%s attempts=%s execution=%s",
            claim.trigger_id,
            outcome.status,
            attempts,
            outcome.execution_id,
        )


# 生产单例（lifespan 门控启动）
workflow_trigger_scheduler = WorkflowTriggerScheduler()

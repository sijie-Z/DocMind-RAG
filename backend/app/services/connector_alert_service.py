"""连接器同步失败告警（批次二十七）。

一次同步运行**终态为 failed** 时（含 sitemap 发现失败、全部页面失败与未预期
异常收尾），若该源 ``alert_on_failure=true`` 且冷却窗口已过，则向组织 owner
与当前 active 的 OrgAdmin 发站内通知（复用
``notification_service.create_notification``，含实时推送）。

旁路语义（与运行历史一致）：告警始终开自己的短事务，任何异常只记日志，
绝不改变同步结果、运行记录或 source 状态。

并发/重复 finalize 去重：发通知前用条件 UPDATE 抢占
``knowledge_sources.last_alert_at``（``alert_on_failure=true AND (last_alert_at
IS NULL OR last_alert_at <= now - cooldown)``）；只有 ``rowcount == 1`` 的调用
才发送，因此并发 finalize / 重试最多告警一次。调用方（``_finish_sync_run``）
另有「运行行从 running 收尾为 failed 且 rowcount==1」的前置判据。

通知与审计只含源类型、错误码/有界错误码集合、收件人数与源 id；绝不写入 URL、
页面正文、收件人邮箱或令牌。
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta

from sqlalchemy import or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.core.time_utils import utcnow
from app.models.knowledge_source import KnowledgeSource
from app.models.organization import Organization
from app.models.rbac import ORG_ADMIN_ROLE_NAME, Role, user_organization_role_association
from app.models.user import User
from app.services import notification_service
from app.services.audit_service import audit_service

logger = logging.getLogger(__name__)

ALERT_TITLE_PREFIX = "连接器同步失败："
ALERT_TARGET_ROUTE = "KnowledgeSources"
ALERT_ACTION = "connector_alert"
MAX_TITLE_LENGTH = 255
MAX_ERROR_CODE_LENGTH = 64
MAX_ERROR_SUMMARY_LENGTH = 500


def _cooldown_minutes() -> int:
    """冷却窗口（分钟）。<=0 视为无冷却（仍由条件 UPDATE 保证单次抢占）。"""
    return max(0, int(settings.CONNECTOR_ALERT_COOLDOWN_MINUTES))


def _max_recipients() -> int:
    return max(1, int(settings.CONNECTOR_ALERT_MAX_RECIPIENTS))


def _bounded_error_code(error_code: str | None) -> str:
    code = (error_code or "").strip()
    return code[:MAX_ERROR_CODE_LENGTH] if code else "unknown"


def _alert_title(source_name: str) -> str:
    """标题：``连接器同步失败：<源名>``，整体截断到通知列宽。"""
    return f"{ALERT_TITLE_PREFIX}{source_name}"[:MAX_TITLE_LENGTH]


def _alert_content(*, source_type: str, error_code: str, error_summary: str | None) -> str:
    """正文：源类型 + 错误码/有界错误码集合 + 建议；不含 URL/正文/邮箱。"""
    parts = [f"数据源类型：{source_type}", f"错误码：{error_code}"]
    summary = (error_summary or "").strip()[:MAX_ERROR_SUMMARY_LENGTH]
    if summary and summary != error_code:
        parts.append(f"错误汇总：{summary}")
    return "；".join(parts) + "。建议检查数据源配置与目标站点可用性，修复后可在数据源页面手动重试。"


def _claim_alert_statement(source_id: str, *, now: datetime, cutoff: datetime):
    """抢占告警资格：原子写 ``last_alert_at``，rowcount==1 才允许发送。"""
    return (
        update(KnowledgeSource)
        .where(
            KnowledgeSource.id == source_id,
            KnowledgeSource.alert_on_failure.is_(True),
            or_(
                KnowledgeSource.last_alert_at.is_(None),
                KnowledgeSource.last_alert_at <= cutoff,
            ),
        )
        .values(last_alert_at=now)
        .execution_options(synchronize_session=False)
    )


async def _load_source(db: AsyncSession, source_id: str):
    """读取告警所需的最小 source 投影（不加载 items，避免多余查询）。"""
    return (
        await db.execute(
            select(
                KnowledgeSource.id,
                KnowledgeSource.organization_id,
                KnowledgeSource.name,
                KnowledgeSource.source_type,
                KnowledgeSource.created_by,
                KnowledgeSource.alert_on_failure,
            ).where(KnowledgeSource.id == source_id)
        )
    ).first()


async def _recipient_user_ids(db: AsyncSession, organization_id: int) -> list[int]:
    """组织 owner + 当前 active 的 OrgAdmin：去重、排除 inactive、按 id 升序、截断上限。"""
    owner_id = (
        await db.execute(select(Organization.owner_id).where(Organization.id == organization_id))
    ).scalar_one_or_none()
    if owner_id is None:
        return []
    candidate_ids = {int(owner_id)}
    role_id = (
        await db.execute(select(Role.id).where(Role.name == ORG_ADMIN_ROLE_NAME))
    ).scalar_one_or_none()
    if role_id is not None:
        rows = await db.execute(
            select(user_organization_role_association.c.user_id).where(
                user_organization_role_association.c.organization_id == organization_id,
                user_organization_role_association.c.role_id == int(role_id),
            )
        )
        candidate_ids.update(int(user_id) for user_id in rows.scalars().all())
    active_rows = await db.execute(
        select(User.id)
        .where(User.id.in_(candidate_ids), User.is_active.is_(True))
        .order_by(User.id.asc())
    )
    return [int(user_id) for user_id in active_rows.scalars().all()][: _max_recipients()]


async def _audit_alert(source, *, sent: int, error_code: str) -> None:
    """审计只含源 id（target_id）/收件人数/错误码，不含邮箱/URL。"""
    try:
        await audit_service.log_activity(
            user_id=int(source.created_by),
            action=ALERT_ACTION,
            target_type="knowledge_source",
            target_id=str(source.id),
            detail=f"同步失败告警：收件人 {sent}，错误码 {error_code}",
        )
    except Exception:
        logger.exception("[CONNECTOR] 同步失败告警审计失败 source=%s", source.id)


async def notify_sync_failure(
    source_id: str,
    *,
    error_code: str | None = None,
    error_summary: str | None = None,
    now: datetime | None = None,
    session_factory=None,
) -> int:
    """终态 failed 后触发告警；返回成功创建的通知数。

    这是**旁路**入口：任何异常（含配置/查询/通知/审计）都被吞掉并记日志，
    调用方的同步结果与运行记录不受影响。
    """
    try:
        return await _notify_sync_failure(
            source_id,
            error_code=error_code,
            error_summary=error_summary,
            now=now,
            session_factory=session_factory,
        )
    except Exception:
        logger.exception("[CONNECTOR] 同步失败告警异常 source=%s（不影响同步结果）", source_id)
        return 0


async def _notify_sync_failure(
    source_id: str,
    *,
    error_code: str | None,
    error_summary: str | None,
    now: datetime | None,
    session_factory,
) -> int:
    factory = session_factory or AsyncSessionLocal
    current = now or utcnow()
    cutoff = current - timedelta(minutes=_cooldown_minutes())
    code = _bounded_error_code(error_code)

    async with factory() as db:
        source = await _load_source(db, source_id)
        if source is None or not bool(source.alert_on_failure):
            return 0
        recipients = await _recipient_user_ids(db, int(source.organization_id))
        if not recipients:
            return 0
        claimed = await db.execute(
            _claim_alert_statement(str(source.id), now=current, cutoff=cutoff)
        )
        await db.commit()
        if claimed.rowcount != 1:
            # 冷却窗口内或并发 finalize 已被其它调用抢占：不重复发送。
            return 0

    title = _alert_title(str(source.name or ""))
    content = _alert_content(
        source_type=str(source.source_type or "url"),
        error_code=code,
        error_summary=error_summary,
    )
    sent = 0
    for user_id in recipients:
        try:
            async with factory() as ndb:
                await notification_service.create_notification(
                    ndb,
                    user_id,
                    title,
                    content,
                    type="system",
                    target_route=ALERT_TARGET_ROUTE,
                    target_id=str(source.id),
                )
            sent += 1
        except Exception:
            # 单个收件人失败不影响其它收件人，更不影响同步。
            logger.exception(
                "[CONNECTOR] 发送同步失败告警失败 source=%s user=%s", source.id, user_id
            )
    await _audit_alert(source, sent=sent, error_code=code)
    return sent

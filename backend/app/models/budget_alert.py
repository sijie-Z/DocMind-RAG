"""组织预算告警记录（批次六十一）。

一行 = 一次「组织 / 月份 / 阈值 / 类型」的告警，唯一约束保证同月同阈值同
类型只落一次（去重真源在 DB，不靠读后写）。只存聚合值（用量与配额快照），
绝不存 prompt、对话内容或任何用户文本。
"""

from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    DateTime,
    ForeignKey,
    Integer,
    Numeric,
    String,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.sql import func

from app.core.database import Base

# kind 取值：token（token 配额） / cost（成本配额）。
BUDGET_ALERT_KINDS: tuple[str, ...] = ("token", "cost")
# status 取值：created（已创建并尝试通知）。保留字段以便后续扩展 ack/resolved。
BUDGET_ALERT_STATUSES: tuple[str, ...] = ("created",)


class BudgetAlert(Base):
    """组织月度预算阈值告警（去重键：organization_id + period + threshold + kind）。"""

    __tablename__ = "budget_alerts"
    __table_args__ = (
        UniqueConstraint(
            "organization_id",
            "period",
            "threshold",
            "kind",
            name="uq_budget_alerts_dedupe",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    organization_id: Mapped[int] = mapped_column(
        ForeignKey("organizations.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
        comment="所属组织（租户根）",
    )
    period: Mapped[str] = mapped_column(
        String(7), nullable=False, comment="月度周期 YYYY-MM（UTC）"
    )
    threshold: Mapped[int] = mapped_column(
        Integer, nullable=False, comment="告警阈值（配额百分比，1-100）"
    )
    kind: Mapped[str] = mapped_column(String(8), nullable=False, comment="配额类型：token / cost")
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="created", comment="告警状态"
    )
    used_value: Mapped[Decimal | None] = mapped_column(
        Numeric(20, 6), nullable=True, comment="触发时聚合用量快照（token 数或 USD）"
    )
    quota_value: Mapped[Decimal | None] = mapped_column(
        Numeric(20, 6), nullable=True, comment="触发时配额快照（token 数或 USD）"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), comment="创建时间"
    )

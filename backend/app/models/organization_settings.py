"""组织级运行设定（D5，B4 四层设定骨架）。

一行 = 一个组织的设定覆盖集。所有列可空：``NULL`` 表示「未覆盖，回退平台
默认」，与 A2 的「无主行不猜归属」同一纪律——绝不把缺省值写成显式值，
否则「生效值 / 来源」两层信息会丢失。

最小集（本期）：
- ``default_provider`` / ``default_model``：默认模型 / Provider 引用；
- ``retrieval_top_k``：检索条数（知识库搜索与 RAG 聊天共用；未设置时各消费
  点保持既有默认：搜索 10、聊天文档 8 / 通用 5）；
- ``allow_privacy_mode``：是否允许成员开启隐私模式（NULL/True = 允许）；
- ``monthly_token_quota``：组织月度 token 配额（NULL = 不限额）；
- ``tool_whitelist``：工具白名单 JSON 数组（NULL = 不限制）。

运行期消费落地节奏：``retrieval_top_k``、``allow_privacy_mode``、
``default_model`` 由 B4 接线；月度配额与工具白名单的强制执行为批次十四
C4 运行策略（配额在 LLM 入口前检查；白名单经 AgentConfig 注入 schema
与执行层）。
"""

from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    ForeignKey,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.sql import func

from app.core.database import Base


class OrganizationSettings(Base):
    """组织设定覆盖集（每个组织至多一行）。"""

    __tablename__ = "organization_settings"
    __table_args__ = (UniqueConstraint("organization_id", name="uq_organization_settings_org"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    organization_id: Mapped[int] = mapped_column(
        ForeignKey("organizations.id", ondelete="CASCADE"),
        nullable=False,
        comment="所属组织（租户根）；随组织删除级联清理",
    )
    default_provider: Mapped[str | None] = mapped_column(
        String(32), comment="默认 Provider 引用；NULL=平台默认"
    )
    default_model: Mapped[str | None] = mapped_column(
        String(100), comment="默认模型；NULL=平台默认"
    )
    retrieval_top_k: Mapped[int | None] = mapped_column(
        Integer, comment="检索 top_k；NULL=各消费点既有默认"
    )
    allow_privacy_mode: Mapped[bool | None] = mapped_column(
        Boolean, comment="是否允许成员开启隐私模式；NULL/True=允许"
    )
    monthly_token_quota: Mapped[int | None] = mapped_column(
        Integer, comment="月度 token 配额；NULL=不限额"
    )
    # 批次六十一：月度成本预算（USD）与告警。成本配额 NULL=不限额；
    # 阈值默认 [80, 100]（百分比）；告警开关 NULL/True=启用；接收人 NULL/空
    # = 组织管理员。只存聚合口径，不含任何内容数据。
    monthly_cost_quota_usd: Mapped[Decimal | None] = mapped_column(
        Numeric(18, 6), comment="月度成本配额（USD）；NULL=不限额"
    )
    budget_warning_thresholds: Mapped[list | None] = mapped_column(
        JSON, comment="预算告警阈值百分比数组；NULL=[80,100]"
    )
    budget_alert_enabled: Mapped[bool | None] = mapped_column(
        Boolean, comment="预算告警开关；NULL/True=启用"
    )
    budget_alert_recipients: Mapped[list | None] = mapped_column(
        JSON, comment="告警接收人 user id 数组；NULL/空=组织管理员"
    )
    tool_whitelist: Mapped[str | None] = mapped_column(
        Text, comment="工具白名单 JSON 数组；NULL=不限制"
    )
    # 批次六十 D：技能脚本开关（NULL/False=关闭）。只有显式 True 才允许提交/
    # 执行 skill_script；执行仍然要求 Docker 沙箱可用（AST 模式明确拒绝）。
    skill_scripts_enabled: Mapped[bool | None] = mapped_column(
        Boolean, comment="是否允许组织技能携带/执行脚本；NULL/False=关闭"
    )
    # 批次六十八：组织级 SMTP（审批/预算/邀请/密码重置邮件）。password 只存
    # Fernet 密文；NULL/空 host/from = 未配置，回退平台 SMTP_* 环境配置。
    smtp_host: Mapped[str | None] = mapped_column(String(255), comment="SMTP 主机；NULL=未配置")
    smtp_port: Mapped[int | None] = mapped_column(Integer, comment="SMTP 端口；NULL=587")
    smtp_username: Mapped[str | None] = mapped_column(String(255), comment="SMTP 用户名")
    smtp_password_encrypted: Mapped[str | None] = mapped_column(
        Text, comment="Fernet 加密的 SMTP 密码（明文不入库）"
    )
    smtp_from_email: Mapped[str | None] = mapped_column(String(255), comment="发件邮箱")
    smtp_from_name: Mapped[str | None] = mapped_column(String(100), comment="发件人显示名")
    smtp_use_tls: Mapped[bool | None] = mapped_column(
        Boolean, comment="是否 STARTTLS/TLS；NULL/True=启用"
    )
    # 批次七十八：组织级 MFA 强制（NULL/False=不强制）。开启后未绑定 MFA 的
    # 成员登录只拿到受限会话（仅可访问 MFA 绑定端点），完成绑定后放行；
    # 关闭开关只解除强制，不删除任何用户 MFA。
    require_mfa: Mapped[bool | None] = mapped_column(
        Boolean, comment="组织是否强制成员启用 MFA；NULL/False=不强制"
    )
    # 批次七十八：审批/预算邮件开关（NULL/True=允许）。in-app 通知不受影响；
    # 用户级同名开关另需允许（生效值 = 组织 AND 用户）。
    email_notify_approval: Mapped[bool | None] = mapped_column(
        Boolean, comment="组织是否允许审批邮件；NULL/True=允许"
    )
    email_notify_budget: Mapped[bool | None] = mapped_column(
        Boolean, comment="组织是否允许预算邮件；NULL/True=允许"
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), onupdate=func.now()
    )

"""组织设置（B4 / D5）API 模型。"""

from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field, field_validator


class OrganizationSettingsUpdate(BaseModel):
    """部分更新：省略的字段保持不变；显式 null 清除覆盖（回退平台默认）。"""

    default_provider: str | None = Field(None, max_length=32)
    default_model: str | None = Field(None, max_length=100)
    retrieval_top_k: int | None = Field(None, ge=1, le=50)
    allow_privacy_mode: bool | None = None
    monthly_token_quota: int | None = Field(None, ge=0)
    # 批次六十一：月度成本配额与告警配置。阈值 1-100（配额百分比）。
    monthly_cost_quota_usd: float | None = Field(None, ge=0, le=1_000_000_000, allow_inf_nan=False)
    budget_warning_thresholds: list[int] | None = None
    budget_alert_enabled: bool | None = None
    budget_alert_recipients: list[int] | None = None
    tool_whitelist: list[str] | None = None
    # 批次六十 D：技能脚本开关；NULL/False=关闭（默认），显式 True 才允许。
    skill_scripts_enabled: bool | None = None
    # 批次七十八：组织级 MFA 强制与审批/预算邮件开关。
    # require_mfa=True 后未绑定 MFA 的成员登录只得到受限会话（仅 MFA 绑定
    # 端点可用），完成绑定后放行；关闭只解除强制，不删除用户 MFA。
    require_mfa: bool | None = None
    email_notify_approval: bool | None = None
    email_notify_budget: bool | None = None

    @field_validator("default_provider", "default_model")
    @classmethod
    def _strip_optional_text(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        # 空串等价于清除覆盖，避免管理端输入框留空后写入无意义空值。
        return stripped or None

    @field_validator("budget_warning_thresholds", mode="before")
    @classmethod
    def _reject_non_int_threshold_items(cls, value: Any) -> Any:
        """拒绝数字字符串等宽松转换：阈值必须是真正的 JSON 整数。

        Pydantic 的 list[int] 默认会把 "80" 转成 80；管理端契约要求类型严格，
        避免字符串阈值悄悄生效。
        """
        if value is None:
            return None
        if not isinstance(value, list):
            raise ValueError("告警阈值必须是整数数组")
        for item in value:
            if isinstance(item, bool) or not isinstance(item, int):
                raise ValueError("告警阈值必须是整数百分比")
        return value

    @field_validator("budget_alert_recipients", mode="before")
    @classmethod
    def _reject_non_int_recipient_items(cls, value: Any) -> Any:
        if value is None:
            return None
        if not isinstance(value, list):
            raise ValueError("告警接收人必须是 user id 数组")
        for item in value:
            if isinstance(item, bool) or not isinstance(item, int):
                raise ValueError("告警接收人必须是正整数 user id")
        return value

    @field_validator("budget_warning_thresholds")
    @classmethod
    def _clean_budget_thresholds(cls, value: list[int] | None) -> list[int] | None:
        if value is None:
            return None
        cleaned: list[int] = []
        for item in value:
            if isinstance(item, bool) or not isinstance(item, int):
                raise ValueError("告警阈值必须是整数百分比")
            if not 1 <= item <= 100:
                raise ValueError("告警阈值必须在 1-100 之间")
            if item not in cleaned:
                cleaned.append(item)
        return sorted(cleaned)

    @field_validator("budget_alert_recipients")
    @classmethod
    def _clean_budget_recipients(cls, value: list[int] | None) -> list[int] | None:
        if value is None:
            return None
        cleaned: list[int] = []
        for item in value:
            if isinstance(item, bool) or not isinstance(item, int) or item <= 0:
                raise ValueError("告警接收人必须是正整数 user id")
            if item not in cleaned:
                cleaned.append(item)
        if len(cleaned) > 100:
            raise ValueError("告警接收人数量不能超过 100")
        return cleaned

    @field_validator("tool_whitelist")
    @classmethod
    def _clean_tool_whitelist(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        cleaned: list[str] = []
        for item in value:
            name = item.strip()
            if not name:
                raise ValueError("工具白名单不能包含空名称")
            if name not in cleaned:
                cleaned.append(name)
        return cleaned


class EffectiveSettingEntry(BaseModel):
    """生效值 + 来源 + 是否需重启（管理端三列展示的契约）。"""

    value: Any = Field(..., description="生效值（组织覆盖或平台默认）")
    source: str = Field(..., description="来源：organization / default")
    requires_restart: bool = Field(..., description="变更后是否需要重启进程")


class WorkspaceUsage(BaseModel):
    """组织工作区用量/上限（批次五十八；只读展示）。"""

    bytes: int = Field(0, description="已用字节")
    files: int = Field(0, description="文件数")
    max_bytes: int | None = Field(None, description="组织字节上限")
    max_files: int | None = Field(None, description="组织文件数上限")


class OrganizationUsage(BaseModel):
    month_tokens: int = Field(..., description="本月已用 token（input+output）")
    monthly_token_quota: int | None = Field(None, description="月度配额；null=不限额")
    # 批次六十一：成本口径与阈值状态（只读）。
    month_cost_usd: float = Field(0.0, description="本月已用成本（USD）")
    monthly_cost_quota_usd: float | None = Field(None, description="月度成本配额；null=不限额")
    token_usage_percent: float | None = Field(None, description="token 用量/配额百分比")
    cost_usage_percent: float | None = Field(None, description="成本用量/配额百分比")
    budget_warning_thresholds: list[int] = Field(
        default_factory=lambda: [80, 100], description="告警阈值百分比列表"
    )
    budget_alert_enabled: bool = Field(True, description="预算告警是否启用")
    workspace: WorkspaceUsage = Field(
        default_factory=WorkspaceUsage, description="会话工作区组织级用量"
    )


class BudgetAlertItem(BaseModel):
    """预算告警历史项（只含聚合值，不含任何内容数据）。"""

    id: int
    period: str
    threshold: int
    kind: str
    status: str
    used_value: float | None = None
    quota_value: float | None = None
    created_at: datetime | None = None


class BudgetAlertListResponse(BaseModel):
    items: list[BudgetAlertItem]


class OrganizationSettingsResponse(BaseModel):
    organization_id: int
    settings: dict[str, EffectiveSettingEntry]
    usage: OrganizationUsage


class OrganizationSettingsAuditItem(BaseModel):
    id: int
    user_id: int
    username: str | None = None
    action: str
    target_type: str | None = None
    target_id: str | None = None
    detail: str | None = None
    created_at: datetime | None = None


class OrganizationSettingsAuditResponse(BaseModel):
    items: list[OrganizationSettingsAuditItem]

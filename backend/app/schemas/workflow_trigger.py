"""工作流触发器 API Schemas（批次七十二）。

约束在端点/服务层做（cron 解析、时区 IANA、版本归属），这里只做形状与
长度校验：避免把「cron 无解」伪装成 500。
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, field_validator

TriggerTypeLiteral = Literal["schedule", "webhook"]


class WorkflowTriggerCreate(BaseModel):
    """创建触发器。"""

    type: TriggerTypeLiteral = Field(..., description="schedule | webhook")
    cron: str | None = Field(None, max_length=100, description="5 字段 cron（schedule 必填）")
    timezone: str = Field("UTC", max_length=64, description="IANA 时区名（只影响 cron）")
    workflow_version_id: int | None = Field(
        None, gt=0, description="固定版本 id；省略 = 触发时解析 latest"
    )
    input_mapping: dict[str, str] | None = Field(
        None,
        validation_alias=AliasChoices("input_mapping", "input_mapping_json"),
        description=(
            "Webhook JSON → workflow input 映射：{工作流输入键: 载荷点路径}；"
            "省略 = 整个 JSON 作为输入"
        ),
    )
    enabled: bool = Field(True, description="创建后是否立即启用")

    @field_validator("input_mapping")
    @classmethod
    def _validate_mapping(cls, value: dict[str, str] | None) -> dict[str, str] | None:
        if value is None:
            return None
        if len(value) > 50:
            raise ValueError("input_mapping 最多 50 个键")
        cleaned: dict[str, str] = {}
        for key, path in value.items():
            if not isinstance(key, str) or not key.strip() or len(key) > 100:
                raise ValueError("input_mapping 的键必须是 1-100 字符")
            if not isinstance(path, str) or not path.strip() or len(path) > 200:
                raise ValueError("input_mapping 的路径必须是 1-200 字符")
            cleaned[key.strip()] = path.strip()
        return cleaned


class WorkflowTriggerUpdate(BaseModel):
    """更新触发器（类型不可变）。未提供的字段保持不变。"""

    model_config = ConfigDict(extra="forbid")

    enabled: bool | None = None
    cron: str | None = Field(None, max_length=100)
    timezone: str | None = Field(None, max_length=64)
    workflow_version_id: int | None = Field(None, gt=0)
    input_mapping: dict[str, str] | None = Field(
        None, validation_alias=AliasChoices("input_mapping", "input_mapping_json")
    )

    @field_validator("input_mapping")
    @classmethod
    def _validate_mapping(cls, value: dict[str, str] | None) -> dict[str, str] | None:
        return WorkflowTriggerCreate._validate_mapping(value)


class WorkflowTriggerTestFire(BaseModel):
    """测试触发：输入直接作为工作流 input（明确标记为 test）。"""

    input: dict[str, Any] = Field(default_factory=dict)

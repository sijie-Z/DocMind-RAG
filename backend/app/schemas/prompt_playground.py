"""Prompt Playground 请求/响应 schema（批次六十三）。

创建实验时一次性提交「数据集 + 2–5 个变体」；变体是**不可变快照**，没有
更新/删除请求模型。运行请求无 body；人工评分、自动评分、提升分别有独立
请求模型。所有上限在服务层重复校验（内部调用不得绕过）。
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

MAX_VARIANTS = 5
MIN_VARIANTS = 2
MAX_CASES = 100
MAX_CASE_ID_CHARS = 64
MAX_QUESTION_CHARS = 2000
MAX_PROMPT_CHARS = 20_000
MAX_CONTEXT_ITEMS = 20
MAX_GOLD_CLAUSES = 20
MAX_MODEL_CHARS = 128
MAX_NAME_CHARS = 100
MAX_DESCRIPTION_CHARS = 500

DatasetKind = Literal["golden", "retrieval_eval", "custom"]


class VariantParams(BaseModel):
    """模型调用参数（只允许有界的已知键；未知键拒绝，防止透传任意 SDK 参数）。"""

    model_config = ConfigDict(extra="forbid")

    temperature: float = Field(0.7, ge=0.0, le=2.0, allow_inf_nan=False)
    top_p: float = Field(1.0, ge=0.0, le=1.0, allow_inf_nan=False)
    max_tokens: int = Field(1024, ge=1, le=8192)

    @field_validator("max_tokens", mode="before")
    @classmethod
    def _reject_bool(cls, value: Any) -> Any:
        if isinstance(value, bool):
            raise ValueError("max_tokens 必须是整数")
        return value


class CustomCaseInput(BaseModel):
    """自定义评测用例：问题 + 可选上下文/金标条款/金标文档 id。"""

    case_id: str | None = Field(None, max_length=MAX_CASE_ID_CHARS)
    question: str = Field(..., min_length=1, max_length=MAX_QUESTION_CHARS)
    context: list[dict[str, Any]] = Field(default_factory=list, max_length=MAX_CONTEXT_ITEMS)
    gold_clauses: list[str] = Field(default_factory=list, max_length=MAX_GOLD_CLAUSES)
    expected_document_ids: list[str] = Field(default_factory=list, max_length=50)

    @field_validator("question")
    @classmethod
    def _strip_question(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("question 不能为空白")
        return stripped

    @field_validator("context")
    @classmethod
    def _flat_context(cls, value: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """上下文条目只接受扁平标量值（评分/拼装都可预期，避免嵌套注入）。"""
        for item in value:
            if not isinstance(item, dict):
                raise ValueError("context 条目必须是对象")
            for key, raw in item.items():
                if isinstance(raw, (dict, list)):
                    raise ValueError(f"context 字段必须是字符串或数字: {key}")
        return value


class DatasetInput(BaseModel):
    """数据集选择：内置 golden 80 / 组织已保存检索评测用例 / 自定义用例。"""

    kind: DatasetKind = Field(..., description="golden / retrieval_eval / custom")
    case_ids: list[str] = Field(
        default_factory=list, max_length=MAX_CASES, description="retrieval_eval 模式的用例 id"
    )
    cases: list[CustomCaseInput] = Field(
        default_factory=list, max_length=MAX_CASES, description="custom 模式的内联用例"
    )
    limit: int = Field(MAX_CASES, ge=1, le=MAX_CASES, description="golden 模式最多取多少条")

    @model_validator(mode="after")
    def _kind_shape(self) -> DatasetInput:
        if self.kind == "custom" and not self.cases:
            raise ValueError("custom 数据集至少需要一条用例")
        if self.kind == "retrieval_eval" and not self.case_ids:
            raise ValueError("retrieval_eval 数据集至少需要一个 case_id")
        return self


class VariantCreate(BaseModel):
    """一个变体：名称 + 提示词（内联或模板快照）+ 模型 + 参数。"""

    name: str = Field(..., min_length=1, max_length=MAX_NAME_CHARS)
    prompt: str | None = Field(None, min_length=1, max_length=MAX_PROMPT_CHARS)
    prompt_template_id: int | None = Field(None, ge=1)
    prompt_template_version: int | None = Field(None, ge=1)
    model: str = Field(..., min_length=1, max_length=MAX_MODEL_CHARS)
    params: VariantParams = Field(default_factory=VariantParams)

    @field_validator("name", "model")
    @classmethod
    def _strip_required(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("不能为空白")
        return stripped

    @model_validator(mode="after")
    def _exactly_one_prompt(self) -> VariantCreate:
        if bool(self.prompt) == bool(self.prompt_template_id):
            raise ValueError("prompt 与 prompt_template_id 必须二选一")
        if self.prompt_template_version is not None and self.prompt_template_id is None:
            raise ValueError("prompt_template_version 必须与 prompt_template_id 一起使用")
        return self


class ExperimentCreate(BaseModel):
    """创建实验：名称/说明 + 数据集快照 + 2–5 个不可变变体。"""

    name: str = Field(..., min_length=1, max_length=MAX_NAME_CHARS)
    description: str | None = Field(None, max_length=MAX_DESCRIPTION_CHARS)
    dataset: DatasetInput
    variants: list[VariantCreate] = Field(..., min_length=MIN_VARIANTS, max_length=MAX_VARIANTS)

    @field_validator("name")
    @classmethod
    def _strip_name(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("名称不能为空白")
        return stripped

    @field_validator("description")
    @classmethod
    def _strip_description(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        return stripped or None

    @field_validator("variants")
    @classmethod
    def _unique_variant_names(cls, value: list[VariantCreate]) -> list[VariantCreate]:
        names = [variant.name for variant in value]
        if len(names) != len(set(names)):
            raise ValueError("变体名称不能重复")
        return value


class ManualScoreRequest(BaseModel):
    """人工 1–5 分（管理员）。note 为可选的短说明，不写日志。"""

    score: int = Field(..., ge=1, le=5)
    note: str | None = Field(None, max_length=300)

    @field_validator("score", mode="before")
    @classmethod
    def _reject_bool(cls, value: Any) -> Any:
        if isinstance(value, bool):
            raise ValueError("score 必须是 1–5 的整数")
        return value

    @field_validator("note")
    @classmethod
    def _strip_note(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        return stripped or None


class AutoScoreRequest(BaseModel):
    """LLM 自动评分：可选指定 run id 子集；单次最多 20 条（有界成本）。"""

    run_ids: list[str] = Field(default_factory=list, max_length=50)
    limit: int = Field(20, ge=1, le=20)


class PromoteRequest(BaseModel):
    """提升确认：必须显式传 confirm=true（前端二次确认）。"""

    confirm: bool = Field(..., description="必须为 true；否则拒绝提升")

    @field_validator("confirm")
    @classmethod
    def _require_confirm(cls, value: bool) -> bool:
        if value is not True:
            raise ValueError("必须显式确认提升（confirm=true）")
        return value

"""通用评测平台请求 schema（数据集 / 标注 / 采样 / 实验）。

服务层对关键输入会再做一次校验（防内部调用绕过 schema）；schema 负责把明显
越界挡在 API 边界（422）。
"""

from __future__ import annotations

import json
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

MAX_DATASET_NAME_CHARS = 200
MAX_DATASET_DESCRIPTION_CHARS = 2000
MAX_CASE_KEY_CHARS = 200
MAX_CASE_INPUT_CHARS = 20_000
MAX_CASE_OUTPUT_CHARS = 20_000
MAX_CASE_TAGS = 30
MAX_CASE_TAG_CHARS = 50
MAX_IMPORT_CONTENT_CHARS = 2 * 1024 * 1024
MAX_ANNOTATION_LABEL_CHARS = 100
MAX_ANNOTATION_NOTES_CHARS = 2000
MAX_SAMPLE_PAYLOAD_CHARS = 50_000
MAX_EXPERIMENT_NAME_CHARS = 200
MAX_PROMPT_CHARS = 10_000

DatasetScope = Literal["org", "personal"]
CaseSource = Literal["golden", "custom", "online", "badcase"]
SampleSource = Literal["run", "chat", "agent", "workflow", "public_kb"]
RegressionMetric = Literal["auto_score", "manual_score", "completion_rate"]
ImportFormat = Literal["json", "csv"]
ExperimentMode = Literal["simulated", "live"]
RetrieverKind = Literal["vector", "hybrid", "keyword", "none"]


def _strip_nonempty(value: str, label: str) -> str:
    stripped = value.strip()
    if not stripped:
        raise ValueError(f"{label}不能为空白")
    return stripped


class DatasetCreate(BaseModel):
    """创建数据集；``scope=org`` 仅组织管理员可建。"""

    name: str = Field(..., min_length=1, max_length=MAX_DATASET_NAME_CHARS)
    description: str | None = Field(None, max_length=MAX_DATASET_DESCRIPTION_CHARS)
    scope: DatasetScope = "org"

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str) -> str:
        return _strip_nonempty(value, "数据集名称")


class DatasetUpdate(BaseModel):
    name: str | None = Field(None, min_length=1, max_length=MAX_DATASET_NAME_CHARS)
    description: str | None = Field(None, max_length=MAX_DATASET_DESCRIPTION_CHARS)

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _strip_nonempty(value, "数据集名称")


class CaseCreate(BaseModel):
    case_key: str | None = Field(None, min_length=1, max_length=MAX_CASE_KEY_CHARS)
    input: str = Field(..., min_length=1, max_length=MAX_CASE_INPUT_CHARS)
    expected_output: str | None = Field(None, max_length=MAX_CASE_OUTPUT_CHARS)
    context: Any | None = None
    metadata: Any | None = None
    tags: list[str] | None = Field(None, max_length=MAX_CASE_TAGS)
    source: CaseSource = "custom"

    @field_validator("case_key")
    @classmethod
    def _validate_key(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _strip_nonempty(value, "用例键")

    @field_validator("input")
    @classmethod
    def _validate_input(cls, value: str) -> str:
        return _strip_nonempty(value, "用例输入")

    @field_validator("tags")
    @classmethod
    def _validate_tags(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        result: list[str] = []
        for tag in value:
            stripped = tag.strip()
            if not stripped:
                raise ValueError("标签不能为空白")
            if len(stripped) > MAX_CASE_TAG_CHARS:
                raise ValueError(f"单个标签不能超过 {MAX_CASE_TAG_CHARS} 字符")
            if stripped not in result:
                result.append(stripped)
        return result


class CaseUpdate(BaseModel):
    case_key: str | None = Field(None, min_length=1, max_length=MAX_CASE_KEY_CHARS)
    input: str | None = Field(None, min_length=1, max_length=MAX_CASE_INPUT_CHARS)
    expected_output: str | None = Field(None, max_length=MAX_CASE_OUTPUT_CHARS)
    context: Any | None = None
    metadata: Any | None = None
    tags: list[str] | None = Field(None, max_length=MAX_CASE_TAGS)
    source: CaseSource | None = None


class DatasetImportRequest(BaseModel):
    """导入内容以文本提交（JSON 数组或 CSV 文本）；服务层限制字节数。"""

    format: ImportFormat = "json"
    content: str = Field(..., min_length=1, max_length=MAX_IMPORT_CONTENT_CHARS)
    source: CaseSource = "custom"


class DatasetFromSourceRequest(BaseModel):
    """从 golden / badcase / 在线样本加入用例。"""

    source: Literal["golden", "badcase", "online"]
    source_ids: list[str] | None = Field(None, max_length=1000)
    limit: int = Field(200, ge=1, le=1000)


class AnnotationClaimRequest(BaseModel):
    dataset_id: int | None = Field(None, ge=1)
    limit: int = Field(10, ge=1, le=50)


class AnnotationCompleteRequest(BaseModel):
    label: str = Field(..., min_length=1, max_length=MAX_ANNOTATION_LABEL_CHARS)
    score: int | None = Field(None, ge=1, le=5)
    notes: str | None = Field(None, max_length=MAX_ANNOTATION_NOTES_CHARS)

    @field_validator("label")
    @classmethod
    def _validate_label(cls, value: str) -> str:
        return _strip_nonempty(value, "标注标签")


class AnnotationSkipRequest(BaseModel):
    notes: str | None = Field(None, max_length=MAX_ANNOTATION_NOTES_CHARS)


class SamplingSettingsUpdate(BaseModel):
    enabled: bool | None = None
    sample_rate: float | None = Field(None, ge=0.0, le=1.0)
    condition: dict[str, Any] | None = None
    max_per_day: int | None = Field(None, ge=1, le=10_000)
    retention_days: int | None = Field(None, ge=1, le=365)
    source: Literal["any", "run", "chat", "agent", "workflow", "public_kb"] | None = None
    target_dataset_id: int | None = Field(None, ge=1)
    # 批次八十三：回归告警设定（默认关闭；阈值/窗口可配置）。
    regression_alert_enabled: bool | None = None
    regression_metric: RegressionMetric | None = None
    regression_threshold: float | None = Field(None, ge=0.0, le=1.0)
    regression_min_samples: int | None = Field(None, ge=1, le=10_000)
    regression_window_hours: int | None = Field(None, ge=1, le=24 * 90)
    regression_baseline_hours: int | None = Field(None, ge=1, le=24 * 365)


class SampleCaptureRequest(BaseModel):
    source: SampleSource
    source_ref: str | None = Field(None, max_length=100)
    payload: Any
    force: bool = False

    @model_validator(mode="after")
    def _validate_payload(self) -> SampleCaptureRequest:
        try:
            text = json.dumps(self.payload, ensure_ascii=False, sort_keys=True)
        except (TypeError, ValueError) as exc:
            raise ValueError("payload 必须是可 JSON 序列化的结构") from exc
        if len(text) > MAX_SAMPLE_PAYLOAD_CHARS:
            raise ValueError(f"payload 不能超过 {MAX_SAMPLE_PAYLOAD_CHARS} 字符")
        return self


class SampleJudgeRequest(BaseModel):
    """显式触发单条在线样本的自动评委（默认不覆盖已有成功自动评分）。"""

    force: bool = False


class RegressionAlertCheckRequest(BaseModel):
    """立即检查一次回归告警（按组织采样设定里的窗口/阈值/开关）。"""

    source: SampleSource | None = None
    dataset_id: int | None = Field(None, ge=1)


class PromoteSamplesRequest(BaseModel):
    dataset_id: int = Field(..., ge=1)
    sample_ids: list[int] = Field(..., min_length=1, max_length=200)


class ExperimentConfig(BaseModel):
    """单个实验配置：检索器 / 重排 / 提示词 / 模型。

    ``mode=simulated`` 是确定性的链路自检（不调用外部模型），不是质量结论；
    ``mode=live`` 才真实调用 LLM。
    """

    retriever: RetrieverKind = "vector"
    rerank: bool = False
    prompt: str = Field("", max_length=MAX_PROMPT_CHARS)
    model: str = Field("", max_length=100)
    mode: ExperimentMode = "simulated"
    price_per_1k_input: float = Field(0.0, ge=0.0, le=1000.0)
    price_per_1k_output: float = Field(0.0, ge=0.0, le=1000.0)


class ExperimentCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=MAX_EXPERIMENT_NAME_CHARS)
    dataset_id: int = Field(..., ge=1)
    config_a: ExperimentConfig
    config_b: ExperimentConfig

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str) -> str:
        return _strip_nonempty(value, "实验名称")

    @model_validator(mode="after")
    def _configs_differ(self) -> ExperimentCreate:
        if self.config_a.model_dump() == self.config_b.model_dump():
            raise ValueError("配置 A 与配置 B 必须不同")
        return self

"""个人技能草稿请求 schema（批次六十 B）。

字段上限只是粗拦；真正的语法/安全校验在
``app.services.user_skill_draft_service``（复用组织技能规则）执行。
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field, model_validator

MAX_NAME_CHARS = 100
MAX_DESCRIPTION_CHARS = 300


class SkillDraftCreate(BaseModel):
    """创建草稿：直接结构化 payload，或从组织技能版本克隆。"""

    name: str | None = Field(default=None, max_length=MAX_NAME_CHARS)
    description: str | None = Field(default=None, max_length=MAX_DESCRIPTION_CHARS)
    payload: dict[str, Any] | None = Field(default=None)
    script: dict[str, Any] | None = Field(default=None)
    source_skill_id: str | None = Field(default=None, max_length=36)
    source_version_no: int | None = Field(default=None, ge=1)

    @model_validator(mode="after")
    def _require_payload_or_source(self) -> SkillDraftCreate:
        has_payload = self.payload is not None
        has_source = self.source_skill_id is not None or self.source_version_no is not None
        if has_payload == has_source:
            raise ValueError("payload 与 source 技能版本必须二选一")
        if has_source and (self.source_skill_id is None or self.source_version_no is None):
            raise ValueError("克隆必须同时提供 source_skill_id 与 source_version_no")
        return self


class SkillDraftUpdate(BaseModel):
    """部分更新（只更新显式提供的字段；script=null 表示移除脚本）。"""

    name: str | None = Field(default=None, max_length=MAX_NAME_CHARS)
    description: str | None = Field(default=None, max_length=MAX_DESCRIPTION_CHARS)
    payload: dict[str, Any] | None = Field(default=None)
    script: dict[str, Any] | None = Field(default=None)

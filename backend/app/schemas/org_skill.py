"""组织技能库请求 schema（批次十）。

字段上限在 schema 层只做防滥用粗拦；真正的语法/安全校验（控制字符、URL/
路径/命令、秘密模式、工具注册表约束）在 ``org_skill_service.normalize_payload``
统一执行——内部调用同样绕不过去。
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

MAX_NAME_CHARS = 100
MAX_DESCRIPTION_CHARS = 300
MAX_REVIEW_NOTE_CHARS = 200


class SkillProposalCreate(BaseModel):
    """提议一个 pending 版本：手工 payload 或从本人完成的任务派生。"""

    skill_id: str | None = Field(default=None, max_length=36, description="已有技能 id（追加版本）")
    name: str | None = Field(
        default=None, max_length=MAX_NAME_CHARS, description="新技能名称（skill_id 缺省时必填）"
    )
    description: str | None = Field(
        default=None, max_length=MAX_DESCRIPTION_CHARS, description="技能说明（仅 UI）"
    )
    payload: dict[str, Any] | None = Field(
        default=None, description="结构化 payload（schema_version/trigger_phrases/tool_sequence）"
    )
    script: dict[str, Any] | None = Field(
        default=None, description="可选脚本 {entry, source}（需组织开启脚本）"
    )
    source_task_id: str | None = Field(
        default=None, max_length=36, description="来源任务 id（必须本人+本组织+COMPLETED）"
    )

    @model_validator(mode="after")
    def _require_payload_or_task(self) -> SkillProposalCreate:
        if self.payload is None and not self.source_task_id:
            raise ValueError("必须提供 payload 或 source_task_id")
        return self


class SkillReviewRequest(BaseModel):
    """审核备注（批准/拒绝共用；仅元数据，不参与运行时）。"""

    note: str | None = Field(default=None, max_length=MAX_REVIEW_NOTE_CHARS)


class SkillEnableRequest(BaseModel):
    """启用某个 approved 版本。"""

    version_no: int = Field(..., ge=1, description="要启用的已批准版本号")


class SkillRollbackRequest(BaseModel):
    """回滚到更早的 approved 版本；version_no 缺省 = 当前版本前最近的批准版本。"""

    version_no: int | None = Field(default=None, ge=1, description="目标版本号（必须更早）")


class SkillCloneRequest(BaseModel):
    """把已有版本克隆为新的 pending 版本（不改写源版本）。"""

    skill_id: str | None = Field(
        default=None, max_length=36, description="目标技能 id；缺省时用 name 新建"
    )
    name: str | None = Field(default=None, max_length=MAX_NAME_CHARS)
    description: str | None = Field(default=None, max_length=MAX_DESCRIPTION_CHARS)

    @model_validator(mode="after")
    def _require_target(self) -> SkillCloneRequest:
        if self.skill_id is None and not (self.name or "").strip():
            raise ValueError("克隆到新技能时必须提供 name")
        return self


class SkillScriptRunRequest(BaseModel):
    """脚本试运行（仅组织管理员 + JWT；有界超时，输出截断）。"""

    timeout_seconds: int = Field(default=10, ge=1, le=10)


class SkillBundleImportRequest(BaseModel):
    """导入技能包：JSON bundle 或 base64 zip 二选一；可显式指定目标组织。"""

    bundle: dict[str, Any] | None = Field(default=None, description="JSON 技能包")
    archive_base64: str | None = Field(
        default=None, max_length=8 * 1024 * 1024, description="zip 包的 base64"
    )
    target_organization_id: int | None = Field(
        default=None, ge=1, description="目标组织；跨组织导入必须显式指定"
    )

    @model_validator(mode="after")
    def _require_one_source(self) -> SkillBundleImportRequest:
        if (self.bundle is None) == (self.archive_base64 is None):
            raise ValueError("bundle 与 archive_base64 必须二选一")
        return self


SkillStatus = Literal["active", "archived", "all"]

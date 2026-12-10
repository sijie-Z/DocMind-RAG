"""个人技能草稿服务（批次六十 B）。

产品边界：

- 草稿作者私有：所有读写都带 ``organization_id + user_id``，跨用户/跨组织
  一律 404（不泄露存在性）；
- 草稿永不进入运行时：只有 ``submit_draft`` 转成组织 pending 版本，经他人
  审核 + 管理员启用后才生效；
- 内容校验复用组织技能同一套规则（1–8 触发短语、1–8 工具、高风险工具拒绝、
  URL/路径/命令/秘密/注入标记拒绝）；脚本另受组织 ``skill_scripts_enabled``
  开关约束；
- 不物理删除：提交后草稿标记 ``submitted`` 只读留档；作者可 ``discard`` 为
  终态并释放配额；重复提交用条件 UPDATE 收敛为 409。
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.exceptions import ConflictError, NotFoundError, ValidationError
from app.models.org_skill import OrgSkill, OrgSkillVersion
from app.models.user_skill_draft import USER_SKILL_DRAFT_STATUSES, UserSkillDraft
from app.services import org_skill_service as skill_service
from app.services.organization_settings_service import organization_settings_service

logger = logging.getLogger(__name__)

STATUS_DRAFT = "draft"
STATUS_SUBMITTED = "submitted"
STATUS_DISCARDED = "discarded"

MAX_DRAFTS_PER_USER = 100
_UNSET = object()


def _now() -> datetime:
    return datetime.now(UTC)


def draft_to_dict(draft: UserSkillDraft, *, include_script_source: bool = False) -> dict[str, Any]:
    data: dict[str, Any] = {
        "id": draft.id,
        "organization_id": draft.organization_id,
        "user_id": draft.user_id,
        "source_skill_id": draft.source_skill_id,
        "source_version_no": draft.source_version_no,
        "name": draft.name,
        "description": draft.description,
        "payload": draft.payload_json,
        "payload_sha256": draft.payload_sha256,
        "script_entry": draft.script_entry,
        "script_sha256": draft.script_sha256,
        "status": draft.status,
        "submitted_skill_id": draft.submitted_skill_id,
        "submitted_version_no": draft.submitted_version_no,
        "created_at": draft.created_at.isoformat() if draft.created_at else None,
        "updated_at": draft.updated_at.isoformat() if draft.updated_at else None,
    }
    if include_script_source:
        data["script_source"] = draft.script_source
    return data


async def _get_own_draft(
    session: AsyncSession, *, organization_id: int, user_id: int, draft_id: str
) -> UserSkillDraft:
    stmt = select(UserSkillDraft).where(
        UserSkillDraft.id == draft_id,
        UserSkillDraft.organization_id == organization_id,
        UserSkillDraft.user_id == user_id,
    )
    draft = (await session.execute(stmt)).scalar_one_or_none()
    if draft is None:
        raise NotFoundError("草稿不存在", resource="user_skill_draft", resource_id=draft_id)
    return draft


async def _normalize_script_for_org(
    session: AsyncSession, organization_id: int, script: Any
) -> dict[str, str] | None:
    normalized = skill_service.normalize_script(script)
    if normalized is None:
        return None
    enabled = await organization_settings_service.skill_scripts_enabled(session, organization_id)
    if not enabled:
        raise skill_service.SkillPayloadError(
            "组织未开启技能脚本（skill_scripts_enabled），不能保存脚本",
            field="script",
        )
    return normalized


async def create_draft(
    session: AsyncSession,
    *,
    organization_id: int,
    user_id: int,
    name: str,
    description: str | None = None,
    payload: Any,
    script: Any | None = None,
    source_skill_id: str | None = None,
    source_version_no: int | None = None,
    commit: bool = True,
) -> UserSkillDraft:
    """创建个人草稿（名称/说明/payload/脚本全部服务端复验）。"""
    count = (
        await session.execute(
            select(func.count())
            .select_from(UserSkillDraft)
            .where(
                UserSkillDraft.organization_id == organization_id,
                UserSkillDraft.user_id == user_id,
                UserSkillDraft.status == STATUS_DRAFT,
            )
        )
    ).scalar() or 0
    if count >= MAX_DRAFTS_PER_USER:
        raise ConflictError(
            f"个人草稿数量已达上限 {MAX_DRAFTS_PER_USER}",
            error_code="USER_SKILL_DRAFT_LIMIT",
        )
    checked_name = skill_service.normalize_name(name)
    checked_description = skill_service.normalize_description(description)
    normalized_payload = skill_service.normalize_payload(payload)
    normalized_script = await _normalize_script_for_org(session, organization_id, script)
    draft = UserSkillDraft(
        id=str(uuid.uuid4()),
        organization_id=organization_id,
        user_id=user_id,
        source_skill_id=source_skill_id,
        source_version_no=source_version_no,
        name=checked_name,
        description=checked_description,
        payload_json=normalized_payload,
        payload_sha256=skill_service.payload_digest(normalized_payload),
        script_entry=normalized_script["entry"] if normalized_script else None,
        script_source=normalized_script["source"] if normalized_script else None,
        script_sha256=normalized_script["sha256"] if normalized_script else None,
        status=STATUS_DRAFT,
    )
    session.add(draft)
    if commit:
        await session.commit()
        await session.refresh(draft)
    else:
        await session.flush()
    return draft


async def create_draft_from_version(
    session: AsyncSession,
    *,
    organization_id: int,
    user_id: int,
    source_skill_id: str,
    source_version_no: int,
    name: str | None = None,
    description: str | None = None,
    commit: bool = True,
) -> UserSkillDraft:
    """从组织技能版本克隆个人草稿（源版本必须哈希完整）。"""
    source_skill = (
        await session.execute(
            select(OrgSkill).where(
                OrgSkill.id == source_skill_id,
                OrgSkill.organization_id == organization_id,
            )
        )
    ).scalar_one_or_none()
    if source_skill is None:
        raise NotFoundError("来源技能不存在", resource="org_skill", resource_id=source_skill_id)
    _, source_version, payload = await skill_service.load_version(
        session,
        organization_id=organization_id,
        skill_id=source_skill_id,
        version_no=source_version_no,
    )
    script = None
    if source_version.script_entry is not None:
        if source_version.script_source is None:
            raise ConflictError("技能脚本元数据不完整", error_code="ORG_SKILL_SCRIPT_CORRUPT")
        script = {"entry": source_version.script_entry, "source": source_version.script_source}
    return await create_draft(
        session,
        organization_id=organization_id,
        user_id=user_id,
        name=name or source_skill.name,
        description=description,
        payload=payload,
        script=script,
        source_skill_id=source_skill_id,
        source_version_no=source_version_no,
        commit=commit,
    )


async def list_drafts(
    session: AsyncSession,
    *,
    organization_id: int,
    user_id: int,
    status: str | None = None,
) -> list[UserSkillDraft]:
    if status is not None and status not in USER_SKILL_DRAFT_STATUSES:
        raise ValidationError("status 必须是 draft/submitted/discarded", field="status")
    stmt = select(UserSkillDraft).where(
        UserSkillDraft.organization_id == organization_id,
        UserSkillDraft.user_id == user_id,
    )
    if status:
        stmt = stmt.where(UserSkillDraft.status == status)
    else:
        # 默认不展示已丢弃草稿（终态留档，但不再占用配额/界面）。
        stmt = stmt.where(UserSkillDraft.status != STATUS_DISCARDED)
    stmt = stmt.order_by(
        func.coalesce(UserSkillDraft.updated_at, UserSkillDraft.created_at).desc()
    ).limit(MAX_DRAFTS_PER_USER)
    return list((await session.execute(stmt)).scalars().all())


async def get_draft(
    session: AsyncSession, *, organization_id: int, user_id: int, draft_id: str
) -> dict[str, Any]:
    draft = await _get_own_draft(
        session, organization_id=organization_id, user_id=user_id, draft_id=draft_id
    )
    return draft_to_dict(draft, include_script_source=True)


async def update_draft(
    session: AsyncSession,
    *,
    organization_id: int,
    user_id: int,
    draft_id: str,
    name: Any = _UNSET,
    description: Any = _UNSET,
    payload: Any = _UNSET,
    script: Any = _UNSET,
    commit: bool = True,
) -> UserSkillDraft:
    """编辑自己的草稿（仅 draft 状态；提交后只读）。"""
    draft = await _get_own_draft(
        session, organization_id=organization_id, user_id=user_id, draft_id=draft_id
    )
    if draft.status != STATUS_DRAFT:
        raise ConflictError("草稿已提交，不能再编辑", error_code="USER_SKILL_DRAFT_SUBMITTED")

    if name is not _UNSET:
        draft.name = skill_service.normalize_name(name)
    if description is not _UNSET:
        draft.description = skill_service.normalize_description(description)
    if payload is not _UNSET:
        normalized = skill_service.normalize_payload(payload)
        draft.payload_json = normalized
        draft.payload_sha256 = skill_service.payload_digest(normalized)
    if script is not _UNSET:
        normalized_script = await _normalize_script_for_org(session, organization_id, script)
        draft.script_entry = normalized_script["entry"] if normalized_script else None
        draft.script_source = normalized_script["source"] if normalized_script else None
        draft.script_sha256 = normalized_script["sha256"] if normalized_script else None
    draft.updated_at = _now()

    if commit:
        await session.commit()
        await session.refresh(draft)
    else:
        await session.flush()
    return draft


async def submit_draft(
    session: AsyncSession,
    *,
    organization_id: int,
    user_id: int,
    draft_id: str,
    commit: bool = True,
) -> tuple[OrgSkill, OrgSkillVersion]:
    """把草稿提交为组织 pending 版本（同名技能追加版本，否则新建技能）。

    事务内：先写 pending 版本，再用条件 UPDATE 把草稿从 draft 翻为 submitted；
    条件失败（并发提交）整体回滚为 409，绝不产生两个 pending 版本。
    """
    draft = await _get_own_draft(
        session, organization_id=organization_id, user_id=user_id, draft_id=draft_id
    )
    if draft.status != STATUS_DRAFT:
        raise ConflictError("草稿已提交，不能重复提交", error_code="USER_SKILL_DRAFT_SUBMITTED")

    script = None
    if draft.script_entry is not None:
        if draft.script_source is None:
            raise ConflictError("草稿脚本元数据不完整", error_code="ORG_SKILL_SCRIPT_CORRUPT")
        script = {"entry": draft.script_entry, "source": draft.script_source}

    target_skill_id = await skill_service.find_skill_id_by_name(
        session, organization_id=organization_id, name=draft.name
    )
    skill, version = await skill_service.create_proposal(
        session,
        organization_id=organization_id,
        user_id=user_id,
        payload=draft.payload_json,
        skill_id=target_skill_id,
        name=draft.name if target_skill_id is None else None,
        description=draft.description if target_skill_id is None else None,
        script=script,
        provenance_extra={"personal_draft_id": draft.id},
        commit=False,
    )

    result = await session.execute(
        update(UserSkillDraft)
        .where(
            UserSkillDraft.id == draft.id,
            UserSkillDraft.organization_id == organization_id,
            UserSkillDraft.user_id == user_id,
            UserSkillDraft.status == STATUS_DRAFT,
        )
        .values(
            status=STATUS_SUBMITTED,
            submitted_skill_id=skill.id,
            submitted_version_no=version.version_no,
            updated_at=_now(),
        )
    )
    if result.rowcount != 1:
        await session.rollback()
        raise ConflictError(
            "草稿已被其他请求提交，请刷新后重试", error_code="USER_SKILL_DRAFT_CONFLICT"
        )
    if commit:
        await session.commit()
        await session.refresh(skill)
        await session.refresh(version)
    else:
        await session.flush()
    return skill, version


async def discard_draft(
    session: AsyncSession,
    *,
    organization_id: int,
    user_id: int,
    draft_id: str,
    commit: bool = True,
) -> UserSkillDraft:
    """作者丢弃自己的草稿（终态留档，不物理删除；释放每用户 100 条配额）。"""
    draft = await _get_own_draft(
        session, organization_id=organization_id, user_id=user_id, draft_id=draft_id
    )
    if draft.status != STATUS_DRAFT:
        raise ConflictError("只有草稿状态可以丢弃", error_code="USER_SKILL_DRAFT_NOT_DISCARDABLE")
    result = await session.execute(
        update(UserSkillDraft)
        .where(
            UserSkillDraft.id == draft.id,
            UserSkillDraft.organization_id == organization_id,
            UserSkillDraft.user_id == user_id,
            UserSkillDraft.status == STATUS_DRAFT,
        )
        .values(status=STATUS_DISCARDED, updated_at=_now())
    )
    if result.rowcount != 1:
        await session.rollback()
        raise ConflictError("草稿状态已变化，请刷新后重试", error_code="USER_SKILL_DRAFT_CONFLICT")
    if commit:
        await session.commit()
        await session.refresh(draft)
    else:
        await session.flush()
    return draft


__all__ = [
    "STATUS_DISCARDED",
    "STATUS_DRAFT",
    "STATUS_SUBMITTED",
    "create_draft",
    "create_draft_from_version",
    "discard_draft",
    "draft_to_dict",
    "get_draft",
    "list_drafts",
    "submit_draft",
    "update_draft",
]

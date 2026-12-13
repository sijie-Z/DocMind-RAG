"""团队模板 CRUD 与子任务汇总（批次七十四）。

组织级团队模板只是「一组角色定义」的持久化；DAG 任务本身不落模板（任务由
调用方每次传入）。所有查询都带 ``organization_id``，跨组织统一 404。
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Sequence

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.multi_agent import (
    MAX_ROLES,
    MultiAgentValidationError,
    SubagentRole,
    parse_roles,
)
from app.exceptions import ConflictError, NotFoundError, ValidationError
from app.models.multi_agent import AgentSubagentRun, AgentTeamTemplate

MAX_TEMPLATE_NAME = 100
MAX_TEMPLATE_DESCRIPTION = 500


def _utcnow() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def template_item(model: AgentTeamTemplate) -> dict[str, Any]:
    roles = model.roles_json if isinstance(model.roles_json, list) else []
    return {
        "id": model.id,
        "organization_id": model.organization_id,
        "name": model.name,
        "description": model.description,
        "roles": roles,
        "created_by": model.created_by,
        "created_at": model.created_at.isoformat() if model.created_at else None,
        "updated_at": model.updated_at.isoformat() if model.updated_at else None,
    }


def _validate_payload(payload: dict[str, Any]) -> tuple[str, str | None, list[dict[str, Any]]]:
    name = payload.get("name")
    if not isinstance(name, str) or not name.strip():
        raise ValidationError("模板 name 不能为空")
    name = name.strip()
    if len(name) > MAX_TEMPLATE_NAME:
        raise ValidationError(f"模板 name 超过 {MAX_TEMPLATE_NAME} 字符上限")
    description = payload.get("description")
    if description is not None:
        if not isinstance(description, str):
            raise ValidationError("模板 description 必须是字符串")
        description = description.strip() or None
        if description is not None and len(description) > MAX_TEMPLATE_DESCRIPTION:
            raise ValidationError(f"模板 description 超过 {MAX_TEMPLATE_DESCRIPTION} 字符上限")
    raw_roles = payload.get("roles")
    if raw_roles is None:
        raise ValidationError("模板 roles 不能为空")
    if isinstance(raw_roles, list) and len(raw_roles) > MAX_ROLES:
        raise ValidationError(f"角色数超过 {MAX_ROLES} 上限")
    try:
        roles = parse_roles(raw_roles)
    except MultiAgentValidationError as exc:
        raise ValidationError(str(exc)) from exc
    if not roles:
        raise ValidationError("模板至少需要一个角色")
    return name, description, [role.to_dict() for role in roles]


async def list_templates(db: AsyncSession, organization_id: int) -> list[dict[str, Any]]:
    rows = (
        (
            await db.execute(
                select(AgentTeamTemplate)
                .where(AgentTeamTemplate.organization_id == organization_id)
                .order_by(AgentTeamTemplate.updated_at.desc(), AgentTeamTemplate.id.desc())
            )
        )
        .scalars()
        .all()
    )
    return [template_item(row) for row in rows]


async def get_template(
    db: AsyncSession, organization_id: int, template_id: int
) -> AgentTeamTemplate:
    row = (
        await db.execute(
            select(AgentTeamTemplate).where(
                AgentTeamTemplate.id == template_id,
                AgentTeamTemplate.organization_id == organization_id,
            )
        )
    ).scalar_one_or_none()
    if row is None:
        # 跨组织与不存在统一 404，不泄露模板归属。
        raise NotFoundError("团队模板不存在")
    return row


async def create_template(
    db: AsyncSession,
    organization_id: int,
    user_id: int | None,
    payload: dict[str, Any],
) -> dict[str, Any]:
    name, description, roles = _validate_payload(payload)
    exists = (
        await db.execute(
            select(func.count(AgentTeamTemplate.id)).where(
                AgentTeamTemplate.organization_id == organization_id,
                AgentTeamTemplate.name == name,
            )
        )
    ).scalar_one()
    if int(exists or 0) > 0:
        raise ConflictError("同组织已存在同名团队模板")
    now = _utcnow()
    row = AgentTeamTemplate(
        organization_id=organization_id,
        name=name,
        description=description,
        roles_json=roles,
        created_by=user_id,
        created_at=now,
        updated_at=now,
    )
    db.add(row)
    await db.commit()
    await db.refresh(row)
    return template_item(row)


async def update_template(
    db: AsyncSession,
    organization_id: int,
    template_id: int,
    payload: dict[str, Any],
) -> dict[str, Any]:
    row = await get_template(db, organization_id, template_id)
    merged = {
        "name": payload.get("name", row.name),
        "description": payload.get("description", row.description),
        "roles": payload.get("roles", row.roles_json),
    }
    name, description, roles = _validate_payload(merged)
    duplicate = (
        await db.execute(
            select(AgentTeamTemplate.id).where(
                AgentTeamTemplate.organization_id == organization_id,
                AgentTeamTemplate.name == name,
                AgentTeamTemplate.id != template_id,
            )
        )
    ).scalar_one_or_none()
    if duplicate is not None:
        raise ConflictError("同组织已存在同名团队模板")
    row.name = name
    row.description = description
    row.roles_json = roles
    row.updated_at = _utcnow()
    await db.commit()
    await db.refresh(row)
    return template_item(row)


async def delete_template(db: AsyncSession, organization_id: int, template_id: int) -> None:
    row = await get_template(db, organization_id, template_id)
    await db.delete(row)
    await db.commit()


def template_roles(template: AgentTeamTemplate) -> tuple[SubagentRole, ...]:
    roles = template.roles_json if isinstance(template.roles_json, list) else []
    try:
        return parse_roles(roles)
    except MultiAgentValidationError as exc:  # pragma: no cover - 写入侧已校验
        raise ValidationError(str(exc)) from exc


def aggregate_subagent_rows(rows: Sequence[Any]) -> dict[str, Any]:
    """按角色/模型汇总子任务 tokens/cost/latency（trace 端点用）。"""
    total_tokens = 0
    total_cost = 0.0
    by_role: dict[str, dict[str, Any]] = {}
    by_model: dict[str, dict[str, Any]] = {}
    statuses: dict[str, int] = {}
    for row in rows:
        status = str(row.status)
        statuses[status] = statuses.get(status, 0) + 1
        tokens = int(row.tokens_in or 0) + int(row.tokens_out or 0)
        cost = float(row.cost_usd or 0.0)
        total_tokens += tokens
        total_cost += cost
        role_key = str(row.role or "default")
        role_bucket = by_role.setdefault(
            role_key, {"role": role_key, "runs": 0, "tokens": 0, "cost_usd": 0.0}
        )
        role_bucket["runs"] += 1
        role_bucket["tokens"] += tokens
        role_bucket["cost_usd"] = round(float(role_bucket["cost_usd"]) + cost, 6)
        model_key = str(row.model or "unknown")
        model_bucket = by_model.setdefault(
            model_key, {"model": model_key, "runs": 0, "tokens": 0, "cost_usd": 0.0}
        )
        model_bucket["runs"] += 1
        model_bucket["tokens"] += tokens
        model_bucket["cost_usd"] = round(float(model_bucket["cost_usd"]) + cost, 6)
    return {
        "total_tokens": total_tokens,
        "cost_usd": round(total_cost, 6),
        "runs": len(rows),
        "statuses": statuses,
        "by_role": sorted(by_role.values(), key=lambda item: item["role"]),
        "by_model": sorted(by_model.values(), key=lambda item: item["model"]),
    }


async def subagent_rows_for_parent(
    db: AsyncSession, organization_id: int, parent_run_id: str
) -> list[AgentSubagentRun]:
    rows = (
        (
            await db.execute(
                select(AgentSubagentRun)
                .where(
                    AgentSubagentRun.organization_id == organization_id,
                    AgentSubagentRun.parent_run_id == parent_run_id,
                )
                .order_by(AgentSubagentRun.created_at, AgentSubagentRun.id)
            )
        )
        .scalars()
        .all()
    )
    return list(rows)

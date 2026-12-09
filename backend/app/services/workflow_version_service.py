"""工作流版本快照 / 发布 / 回滚的领域辅助（批次五十一）。

本模块只做与数据库/纯函数相关的领域逻辑，事务边界（commit / rollback）由
端点负责：

- ``create_version`` / ``save_workflow_version``：保存即生成**新不可变版本**；
  内容与当前版本完全一致时跳过（自动保存 500ms 防抖不会制造重复快照）。
- ``resolve_execution_version``：执行只读**已发布版本**，无发布版本时回退
  当前版本；两者都缺失（迁移前历史工作流）返回 ``None``，调用方回退旧
  ``workflows.flow_data``，执行记录如实写 NULL（未知版本）。
- ``publish_version`` / ``rollback_to_version``：发布只改指针；回滚复制旧
  快照为**新版本**（version_number+1），历史版本永不被改写。
- ``diff_flow_data``：结构化节点/边增删改摘要，列表/字段数有界，不返回
  节点原文（只返回 id / type / 字段名）。
"""

from __future__ import annotations

import copy
import json
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.time_utils import utcnow
from app.models.workflow import Workflow, WorkflowVersion

# 单类增删改列表 / 单节点 data 变更键的上限：diff 响应大小有界。
MAX_DIFF_ITEMS = 100
MAX_DIFF_DATA_KEYS = 50
# 运行配置字段（WorkflowConfig 顶层）：版本 diff 必须能看出这些变化。
CONFIG_FIELDS = ("allowed_tools", "max_cost_usd", "max_tokens")


def _canonical(value: Any) -> str:
    """稳定序列化（键排序、紧凑分隔符）用于内容相等判断。"""
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)


def _normalize_flow(flow_data: Any) -> dict[str, Any]:
    if not isinstance(flow_data, dict):
        return {"nodes": [], "edges": []}
    nodes = flow_data.get("nodes")
    edges = flow_data.get("edges")
    normalized = dict(flow_data)
    normalized["nodes"] = nodes if isinstance(nodes, list) else []
    normalized["edges"] = edges if isinstance(edges, list) else []
    return normalized


def _map_by_id(items: list[Any]) -> dict[str, dict[str, Any]]:
    mapped: dict[str, dict[str, Any]] = {}
    for item in items:
        if isinstance(item, dict) and isinstance(item.get("id"), str):
            mapped[item["id"]] = item
    return mapped


def _bounded(items: list[Any], limit: int) -> tuple[list[Any], bool]:
    return items[:limit], len(items) > limit


def _changed_keys(before: dict[str, Any], after: dict[str, Any]) -> list[str]:
    keys = set(before) | set(after)
    return sorted(key for key in keys if _canonical(before.get(key)) != _canonical(after.get(key)))


def _diff_nodes(
    before: dict[str, dict[str, Any]], after: dict[str, dict[str, Any]]
) -> tuple[dict[str, Any], bool]:
    added_ids = sorted(set(after) - set(before))
    removed_ids = sorted(set(before) - set(after))
    modified: list[dict[str, Any]] = []
    truncated = False
    for node_id in sorted(set(before) & set(after)):
        old_node, new_node = before[node_id], after[node_id]
        if _canonical(old_node) == _canonical(new_node):
            continue
        fields, fields_truncated = _bounded(_changed_keys(old_node, new_node), MAX_DIFF_DATA_KEYS)
        data_keys = _changed_keys(
            old_node.get("data") if isinstance(old_node.get("data"), dict) else {},
            new_node.get("data") if isinstance(new_node.get("data"), dict) else {},
        )
        data_keys_bounded, data_truncated = _bounded(data_keys, MAX_DIFF_DATA_KEYS)
        truncated = truncated or fields_truncated or data_truncated
        modified.append(
            {
                "id": node_id,
                "type": new_node.get("type") or old_node.get("type"),
                "fields": fields,
                "data_keys": data_keys_bounded,
            }
        )

    modified_count = len(modified)
    added = [{"id": node_id, "type": after[node_id].get("type")} for node_id in added_ids]
    removed = [{"id": node_id, "type": before[node_id].get("type")} for node_id in removed_ids]
    added, added_truncated = _bounded(added, MAX_DIFF_ITEMS)
    removed, removed_truncated = _bounded(removed, MAX_DIFF_ITEMS)
    modified, modified_truncated = _bounded(modified, MAX_DIFF_ITEMS)
    return {
        "added": added,
        "removed": removed,
        "modified": modified,
        "counts": {
            "added": len(added_ids),
            "removed": len(removed_ids),
            "modified": modified_count,
        },
    }, truncated or added_truncated or removed_truncated or modified_truncated


def _diff_edges(
    before: dict[str, dict[str, Any]], after: dict[str, dict[str, Any]]
) -> tuple[dict[str, Any], bool]:
    added_ids = sorted(set(after) - set(before))
    removed_ids = sorted(set(before) - set(after))
    modified: list[dict[str, Any]] = []
    truncated = False
    for edge_id in sorted(set(before) & set(after)):
        old_edge, new_edge = before[edge_id], after[edge_id]
        if _canonical(old_edge) == _canonical(new_edge):
            continue
        fields, fields_truncated = _bounded(_changed_keys(old_edge, new_edge), MAX_DIFF_DATA_KEYS)
        truncated = truncated or fields_truncated
        modified.append({"id": edge_id, "fields": fields})

    def brief(edge: dict[str, Any]) -> dict[str, Any]:
        return {"id": edge.get("id"), "source": edge.get("source"), "target": edge.get("target")}

    modified_count = len(modified)
    added = [brief(after[edge_id]) for edge_id in added_ids]
    removed = [brief(before[edge_id]) for edge_id in removed_ids]
    added, added_truncated = _bounded(added, MAX_DIFF_ITEMS)
    removed, removed_truncated = _bounded(removed, MAX_DIFF_ITEMS)
    modified, modified_truncated = _bounded(modified, MAX_DIFF_ITEMS)
    return {
        "added": added,
        "removed": removed,
        "modified": modified,
        "counts": {
            "added": len(added_ids),
            "removed": len(removed_ids),
            "modified": modified_count,
        },
    }, truncated or added_truncated or removed_truncated or modified_truncated


def _bounded_value(value: Any) -> tuple[Any, bool]:
    """列表值有界（allowed_tools 可能很长）；标量原样返回。"""
    if isinstance(value, list):
        return _bounded(value, MAX_DIFF_ITEMS)
    return value, False


def _diff_config(
    from_flow: dict[str, Any], to_flow: dict[str, Any]
) -> tuple[list[dict[str, Any]], bool]:
    """运行配置字段（allowed_tools / max_cost_usd / max_tokens）结构化 diff。"""
    changes: list[dict[str, Any]] = []
    truncated = False
    for field in CONFIG_FIELDS:
        before = from_flow.get(field)
        after = to_flow.get(field)
        if _canonical(before) == _canonical(after):
            continue
        before_bounded, before_truncated = _bounded_value(before)
        after_bounded, after_truncated = _bounded_value(after)
        truncated = truncated or before_truncated or after_truncated
        changes.append({"field": field, "before": before_bounded, "after": after_bounded})
    return changes, truncated


def diff_flow_data(from_flow: Any, to_flow: Any) -> dict[str, Any]:
    """结构化 diff：节点/边增删改 + 运行配置字段；列表与字段名均有界。"""
    from_normalized = _normalize_flow(from_flow)
    to_normalized = _normalize_flow(to_flow)
    nodes, nodes_truncated = _diff_nodes(
        _map_by_id(from_normalized["nodes"]), _map_by_id(to_normalized["nodes"])
    )
    edges, edges_truncated = _diff_edges(
        _map_by_id(from_normalized["edges"]), _map_by_id(to_normalized["edges"])
    )
    config, config_truncated = _diff_config(from_normalized, to_normalized)
    summary = {
        "nodes_added": nodes["counts"]["added"],
        "nodes_removed": nodes["counts"]["removed"],
        "nodes_modified": nodes["counts"]["modified"],
        "edges_added": edges["counts"]["added"],
        "edges_removed": edges["counts"]["removed"],
        "edges_modified": edges["counts"]["modified"],
        "config_changed": len(config),
    }
    return {
        "nodes": {key: nodes[key] for key in ("added", "removed", "modified")},
        "edges": {key: edges[key] for key in ("added", "removed", "modified")},
        "config": {"changed": config},
        "summary": summary,
        "truncated": nodes_truncated or edges_truncated or config_truncated,
    }


# ── 版本查询 / 创建 ──────────────────────────────────────────────────────


async def get_version_by_id(
    db: AsyncSession, workflow_id: int, version_id: int | None
) -> WorkflowVersion | None:
    """按 id 取版本，且必须属于指定 workflow（跨 workflow 一律视为不存在）。"""
    if not version_id:
        return None
    result = await db.execute(
        select(WorkflowVersion).where(
            WorkflowVersion.id == version_id,
            WorkflowVersion.workflow_id == workflow_id,
        )
    )
    return result.scalar_one_or_none()


async def get_version_by_number(
    db: AsyncSession, workflow_id: int, version_number: int
) -> WorkflowVersion | None:
    result = await db.execute(
        select(WorkflowVersion).where(
            WorkflowVersion.workflow_id == workflow_id,
            WorkflowVersion.version_number == version_number,
        )
    )
    return result.scalar_one_or_none()


async def get_version_number_by_id(
    db: AsyncSession, workflow_id: int, version_id: int | None
) -> int | None:
    """只取版本号（不 hydrate ``flow_data``）：用于工作流响应的版本指针。

    列表/详情工作流响应只需要 current/published 的 version_number；完整快照
    仅在版本详情/执行解析时读取，避免大 ``flow_data`` 拖慢列表。
    """
    if not version_id:
        return None
    result = await db.execute(
        select(WorkflowVersion.version_number).where(
            WorkflowVersion.id == version_id,
            WorkflowVersion.workflow_id == workflow_id,
        )
    )
    return result.scalar_one_or_none()


async def next_version_number(db: AsyncSession, workflow_id: int) -> int:
    result = await db.execute(
        select(func.max(WorkflowVersion.version_number)).where(
            WorkflowVersion.workflow_id == workflow_id
        )
    )
    return int(result.scalar() or 0) + 1


def snapshot_matches(
    version: WorkflowVersion | None,
    *,
    name: str,
    description: str | None,
    flow_data: Any,
) -> bool:
    """当前版本快照是否与待保存内容完全一致（避免自动保存制造重复版本）。"""
    if version is None:
        return False
    return (
        _canonical(version.name) == _canonical(name)
        and _canonical(version.description) == _canonical(description)
        and _canonical(version.flow_data) == _canonical(flow_data)
    )


async def create_version(
    db: AsyncSession,
    workflow: Workflow,
    *,
    flow_data: Any,
    name: str,
    description: str | None,
    actor_id: int | None,
    published: bool = False,
) -> WorkflowVersion:
    """追加一个不可变版本；只 flush（事务边界由调用方决定）。"""
    version = WorkflowVersion(
        workflow_id=workflow.id,
        organization_id=workflow.organization_id,
        version_number=await next_version_number(db, workflow.id),
        flow_data=copy.deepcopy(flow_data),
        name=name,
        description=description,
        created_by=actor_id,
        created_at=utcnow(),
        published_at=utcnow() if published else None,
    )
    db.add(version)
    await db.flush()
    return version


async def save_workflow_version(
    db: AsyncSession, workflow: Workflow, actor_id: int | None
) -> tuple[WorkflowVersion | None, bool]:
    """保存当前 workflow 字段为版本；内容未变返回 (当前版本, False)。

    返回的布尔值表示是否**新建**了版本（供端点决定提示/响应）。
    """
    current = await get_version_by_id(db, workflow.id, workflow.current_version_id)
    if snapshot_matches(
        current,
        name=workflow.name,
        description=workflow.description,
        flow_data=workflow.flow_data,
    ):
        return current, False

    version = await create_version(
        db,
        workflow,
        flow_data=workflow.flow_data,
        name=workflow.name,
        description=workflow.description,
        actor_id=actor_id,
    )
    workflow.current_version_id = version.id
    return version, True


async def resolve_execution_version(db: AsyncSession, workflow: Workflow) -> WorkflowVersion | None:
    """执行版本解析：published → current → None（迁移前历史工作流）。

    指针指向外 workflow 的脏数据一律忽略（``get_version_by_id`` 同时校验
    workflow_id），绝不把别的 workflow 的快照拿来执行。

    使用 ``getattr`` 读取指针：执行端点历史上允许轻量 fake/SimpleNamespace
    workflow（issue #268 超管无组织判据），缺列时按「无版本」降级，保持旧行为。
    """
    published_version_id = getattr(workflow, "published_version_id", None)
    current_version_id = getattr(workflow, "current_version_id", None)
    for version_id in (published_version_id, current_version_id):
        version = await get_version_by_id(db, workflow.id, version_id)
        if version is not None:
            return version
    return None


async def publish_version(db: AsyncSession, workflow: Workflow, version: WorkflowVersion) -> None:
    """把指定版本设为已发布；只记录首次发布时间，不重写快照。"""
    workflow.published_version_id = version.id
    if version.published_at is None:
        version.published_at = utcnow()


async def rollback_to_version(
    db: AsyncSession,
    workflow: Workflow,
    source: WorkflowVersion,
    actor_id: int | None,
) -> WorkflowVersion:
    """回滚 = 复制旧快照为**新版本**并指向它；历史版本保持原样（审计）。"""
    version = await create_version(
        db,
        workflow,
        flow_data=source.flow_data,
        name=workflow.name,
        description=workflow.description,
        actor_id=actor_id,
    )
    workflow.current_version_id = version.id
    workflow.flow_data = copy.deepcopy(source.flow_data)
    return version
